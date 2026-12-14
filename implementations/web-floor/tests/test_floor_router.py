import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
API_DIR = ROOT / "api"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

import floor_router as router
from floor_state import ConversationState


FLOOR_MANAGER_IDENTITY = {"speakerUri": "tag:web-floor,2026:manager", "serviceUrl": "http://localhost:8090/"}


def utterance_event(text, speaker_uri, to=None, private=False):
    event = {
        "eventType": "utterance",
        "parameters": {"dialogEvent": {"speakerUri": speaker_uri, "features": {"text": {"tokens": [{"value": text}]}}}},
    }
    if to is not None:
        event["to"] = {**to, "private": private} if private else to
    return event


def envelope(sender_speaker_uri, events):
    return {"openFloor": {"conversation": {"id": "conv-1"}, "sender": {"speakerUri": sender_speaker_uri}, "events": events}}


class FakeDeliver:
    """Records every call and returns a scripted reply per target URL."""

    def __init__(self, replies=None):
        self.replies = replies or {}
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, target_url, sent_envelope, timeout):
        with self._lock:
            self.calls.append((target_url, sent_envelope))
        return self.replies.get(target_url, [])


class NoConvenerUtteranceTests(unittest.TestCase):
    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        self.conv.add_conversant("tag:skeptic", "http://localhost:8206/", "Devil's Advocate")
        # Real usage always reconciles floor_granted down to False right
        # after invite (the router's auto-revoke, per the project's
        # documented deviation) -- match that steady state here instead of
        # the spec-literal True the raw dataclass defaults to, so these
        # tests reflect what a real post-invite conversant actually looks
        # like. Individual tests override this explicitly where relevant.
        self.conv.get_conversant("tag:market").floor_granted = False
        self.conv.get_conversant("tag:skeptic").floor_granted = False

    def test_utterance_from_human_pass_throughs_to_all_conversants(self):
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("evaluate this idea", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        called_urls = {url for url, _ in deliver.calls}
        self.assertEqual(called_urls, {"http://localhost:8200/", "http://localhost:8206/"})

    def test_utterance_from_non_floor_holder_is_ignored(self):
        # Neither conversant currently holds the floor (default state after
        # setUp's add_conversant calls, before any grant).
        self.conv.get_conversant("tag:market").floor_granted = False
        deliver = FakeDeliver()
        in_env = envelope("tag:market", [utterance_event("I have thoughts", "tag:market")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(deliver.calls, [])

    def test_utterance_from_floor_holder_is_delivered(self):
        self.conv.get_conversant("tag:market").floor_granted = True
        deliver = FakeDeliver()
        in_env = envelope("tag:market", [utterance_event("TAM is $1B", "tag:market")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        # Delivered to the OTHER conversant, never back to the sender itself.
        called_urls = {url for url, _ in deliver.calls}
        self.assertEqual(called_urls, {"http://localhost:8206/"})

    def test_private_utterance_narrows_to_one_recipient(self):
        deliver = FakeDeliver()
        in_env = envelope(
            "tag:human",
            [utterance_event("psst", "tag:human", to={"speakerUri": "tag:market"}, private=True)],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        called_urls = {url for url, _ in deliver.calls}
        self.assertEqual(called_urls, {"http://localhost:8200/"})

    def test_reply_from_floor_holder_is_reprocessed_and_broadcast_onward(self):
        # market still holds the floor when it replies (nothing in the
        # no-convener path auto-revokes after speaking -- that's a
        # convener decision, out of Phase 1 scope), so per the table its
        # reply utterance is itself Pass-Through too. skeptic therefore
        # receives TWO deliveries: the original human broadcast, and a
        # second one from market's reply being reprocessed and rebroadcast.
        deliver = FakeDeliver(replies={
            "http://localhost:8200/": [utterance_event("my analysis", "tag:market")],
        })
        self.conv.get_conversant("tag:market").floor_granted = True
        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        skeptic_calls = [c for c in deliver.calls if c[0] == "http://localhost:8206/"]
        self.assertEqual(len(skeptic_calls), 2)
        self.assertIn(utterance_event("my analysis", "tag:market")["parameters"], [e.get("parameters") for e in executed])

    def test_reply_from_a_speaker_revoked_mid_turn_is_ignored_not_broadcast(self):
        # market is granted the floor, gets the broadcast, and its reply
        # comes back -- but its floor was revoked as a side effect of
        # answering (exactly what a convener decision will do starting in
        # Phase 3). By the time that reply re-enters the table, market no
        # longer holds the floor, so its reply must be Ignored: skeptic
        # gets only the ONE delivery from the original human broadcast,
        # not a second one from market's (now-ignored) reply.
        self.conv.get_conversant("tag:market").floor_granted = True
        calls = []

        def deliver_and_revoke(target_url, sent_envelope, timeout):
            calls.append(target_url)
            if target_url == "http://localhost:8200/":
                self.conv.get_conversant("tag:market").floor_granted = False
                return [utterance_event("my analysis", "tag:market")]
            return []

        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])
        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver_and_revoke)

        self.assertEqual(calls.count("http://localhost:8200/"), 1)
        self.assertEqual(calls.count("http://localhost:8206/"), 1)

    def test_concurrent_delivery_reaches_all_targets(self):
        self.conv.add_conversant("tag:funding", "http://localhost:8204/", "Funding Strategist")
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        called_urls = {url for url, _ in deliver.calls}
        self.assertEqual(called_urls, {"http://localhost:8200/", "http://localhost:8206/", "http://localhost:8204/"})


    def test_turn_capped_specialist_is_regranted_on_the_next_human_round(self):
        # >2 specialists: a reply self-revokes its speaker (one comment per
        # turn). With no convener to grant it back, the next human question
        # must, or that specialist would be silent for the rest of the
        # conversation. A specialist revoked some other way stays revoked.
        self.conv.add_conversant("tag:funding", "http://localhost:8204/", "Funding Strategist")
        self.conv.get_conversant("tag:market").floor_granted = True
        deliver = FakeDeliver(replies={
            "http://localhost:8200/": [utterance_event("TAM is $1B", "tag:market")],
        })

        router.process_envelope(self.conv, envelope("tag:human", [utterance_event("go", "tag:human")]), FLOOR_MANAGER_IDENTITY, deliver)
        market = self.conv.get_conversant("tag:market")
        self.assertFalse(market.floor_granted)
        self.assertTrue(market.turn_capped)

        executed = router.process_envelope(self.conv, envelope("tag:human", [utterance_event("again", "tag:human")]), FLOOR_MANAGER_IDENTITY, deliver)

        granted = [e["to"]["speakerUri"] for e in executed if e.get("eventType") == "grantFloor"]
        self.assertEqual(granted, ["tag:market"])
        self.assertFalse(self.conv.get_conversant("tag:skeptic").floor_granted)
        market_replies = [
            e for e in executed
            if e.get("eventType") == "utterance"
            and e["parameters"]["dialogEvent"]["speakerUri"] == "tag:market"
        ]
        self.assertEqual(len(market_replies), 1)


class NoConvenerControlEventTests(unittest.TestCase):
    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")

    def test_invite_adds_conversant_and_grants_floor(self):
        # No convener to grant the floor later, so the invitee keeps the
        # spec-default floor -- and is told so explicitly, since agents like
        # base_strategy_agent.py stay silent until they see a grantFloor.
        deliver = FakeDeliver()
        in_env = envelope(
            "tag:human",
            [{"eventType": "invite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        )

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        conversant = self.conv.get_conversant("tag:market")
        self.assertIsNotNone(conversant)
        self.assertTrue(conversant.floor_granted)
        self.assertEqual([e["eventType"] for e in executed], ["invite", "grantFloor"])
        sent_types = [sent["openFloor"]["events"][0]["eventType"] for url, sent in deliver.calls if url == "http://localhost:8200/"]
        self.assertEqual(sent_types, ["invite", "grantFloor"])

    def test_invite_with_a_convener_registered_auto_revokes(self):
        self.conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        self.conv.convener_speaker_uri = "tag:convener"
        # Convener trivially approves whatever control event it's delegated.
        deliver = FakeDeliver(replies={})

        def approving_deliver(target_url, sent_envelope, timeout):
            deliver(target_url, sent_envelope, timeout)
            sent_event = sent_envelope["openFloor"]["events"][0]
            if target_url == "http://localhost:8199/" and "roundHistory" in (sent_event.get("parameters") or {}):
                return [{k: v for k, v in sent_event.items() if k != "parameters"}]
            return []

        in_env = envelope(
            "tag:human",
            [{"eventType": "invite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, approving_deliver)

        self.assertFalse(self.conv.get_conversant("tag:market").floor_granted)

    def test_convener_registering_later_revokes_earlier_invitees(self):
        def deliver(target_url, sent_envelope, timeout):
            event_type = sent_envelope["openFloor"]["events"][0]["eventType"]
            if target_url == "http://localhost:8199/":
                if event_type == "invite":
                    return [{"eventType": "acceptInvite"}]
                if event_type == "getManifests":
                    return publish_manifests_reply(is_convener=True)
            return []

        router.process_envelope(self.conv, envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}},
        ]), FLOOR_MANAGER_IDENTITY, deliver)
        self.assertTrue(self.conv.get_conversant("tag:market").floor_granted)

        executed = router.process_envelope(self.conv, envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:convener", "serviceUrl": "http://localhost:8199/"}},
        ]), FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(self.conv.convener_speaker_uri, "tag:convener")
        self.assertFalse(self.conv.get_conversant("tag:market").floor_granted)
        self.assertFalse(self.conv.get_conversant("tag:convener").floor_granted)
        revoked = [e["to"]["speakerUri"] for e in executed if e.get("eventType") == "revokeFloor"]
        self.assertIn("tag:market", revoked)

    def test_invite_is_delivered_to_the_invitee(self):
        deliver = FakeDeliver()
        in_env = envelope(
            "tag:human",
            [{"eventType": "invite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        called_urls = {url for url, _ in deliver.calls}
        self.assertIn("http://localhost:8200/", called_urls)

    def test_uninvite_removes_conversant(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver()
        in_env = envelope(
            "tag:human",
            [{"eventType": "uninvite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertIsNone(self.conv.get_conversant("tag:market"))

    def test_request_floor_auto_grants(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver()
        in_env = envelope(
            "tag:market",
            [{"eventType": "requestFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        )

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertTrue(self.conv.get_conversant("tag:market").floor_granted)
        self.assertTrue(any(e.get("eventType") == "grantFloor" for e in executed))

    def test_grant_and_revoke_floor_update_state(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver()

        router.process_envelope(
            self.conv,
            envelope("tag:human", [{"eventType": "grantFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}]),
            FLOOR_MANAGER_IDENTITY, deliver,
        )
        self.assertTrue(self.conv.get_conversant("tag:market").floor_granted)

        router.process_envelope(
            self.conv,
            envelope("tag:human", [{"eventType": "revokeFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}]),
            FLOOR_MANAGER_IDENTITY, deliver,
        )
        self.assertFalse(self.conv.get_conversant("tag:market").floor_granted)

    def test_accept_invite_marks_accepted(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver()
        in_env = envelope("tag:market", [{"eventType": "acceptInvite"}])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertTrue(self.conv.get_conversant("tag:market").accepted)

    def test_decline_invite_removes_conversant(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver()
        in_env = envelope("tag:market", [{"eventType": "declineInvite"}])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertIsNone(self.conv.get_conversant("tag:market"))

    def test_bye_removes_conversant(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver()
        in_env = envelope("tag:market", [{"eventType": "bye"}])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertIsNone(self.conv.get_conversant("tag:market"))


def publish_manifests_reply(is_convener):
    return [{
        "eventType": "publishManifests",
        "parameters": {
            "servicingManifests": [
                {"identification": {"speakerUri": "tag:convener", "serviceUrl": "http://localhost:8199/", "openFloorRoles": {"convener": is_convener}}}
            ],
            "discoveryManifests": [],
        },
    }]


class ConvenerDetectionTests(unittest.TestCase):
    """Auto-detection is manifest-based (openFloorRoles.convener), not a
    hardcoded port -- fires when a conversant accepts its invite."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")

    def test_accept_invite_from_a_convener_registers_it(self):
        deliver = FakeDeliver(replies={"http://localhost:8199/": publish_manifests_reply(is_convener=True)})
        in_env = envelope("tag:convener", [{"eventType": "acceptInvite"}])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(self.conv.convener_speaker_uri, "tag:convener")
        self.assertTrue(self.conv.get_conversant("tag:convener").is_convener)

    def test_accept_invite_from_a_non_convener_does_not_register(self):
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        deliver = FakeDeliver(replies={"http://localhost:8200/": publish_manifests_reply(is_convener=False)})
        in_env = envelope("tag:market", [{"eventType": "acceptInvite"}])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertIsNone(self.conv.convener_speaker_uri)
        self.assertFalse(self.conv.get_conversant("tag:market").is_convener)

    def test_detection_is_skipped_once_a_convener_is_already_registered(self):
        self.conv.convener_speaker_uri = "tag:convener"
        self.conv.get_conversant("tag:convener").is_convener = True
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        deliver = FakeDeliver(replies={"http://localhost:8200/": publish_manifests_reply(is_convener=False)})
        in_env = envelope("tag:market", [{"eventType": "acceptInvite"}])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        # No getManifests probe should even have been sent to market, since
        # a convener is already registered for this conversation.
        market_calls = [c for c in deliver.calls if c[0] == "http://localhost:8200/"]
        self.assertEqual(market_calls, [])

    def test_detected_when_acceptinvite_arrives_as_a_reply_to_our_own_invite(self):
        # Real-world shape (unlike the tests above, which hand acceptInvite
        # straight in as a top-level event): the HUMAN sends an `invite`,
        # convener's acceptInvite comes back nested as a reply via
        # deliver_and_collect with no sender/dialogEvent of its own, and the
        # original envelope's sender is the human throughout. Detection must
        # still attribute that reply to convener, not to the human --
        # regression test for the missing-_ORIGIN_KEY bug where
        # resolve_sender_speaker_uri fell back to the envelope-level sender
        # for any event without its own sender info.
        self.conv = ConversationState(conv_id="conv-1")  # no pre-added convener conversant this time

        def deliver(target_url, sent_envelope, timeout):
            sent_events = sent_envelope["openFloor"]["events"]
            event_type = sent_events[0]["eventType"]
            if target_url != "http://localhost:8199/":
                return []
            if event_type == "invite":
                return [{"eventType": "acceptInvite"}]
            if event_type == "getManifests":
                return publish_manifests_reply(is_convener=True)
            return []

        in_env = envelope(
            "tag:human",
            [{"eventType": "invite", "to": {"speakerUri": "tag:convener", "serviceUrl": "http://localhost:8199/"}}],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(self.conv.convener_speaker_uri, "tag:convener")
        self.assertTrue(self.conv.get_conversant("tag:convener").is_convener)
        self.assertTrue(self.conv.get_conversant("tag:convener").accepted)

    def test_inviting_the_convener_does_not_infinite_loop_on_its_own_auto_revoke(self):
        # apply_local_state's invite handling always queues a REVOKE_FLOOR
        # for the newly-added conversant -- including when that conversant
        # IS the convener. Once convener registration lands mid-loop (right
        # after its acceptInvite is processed), that pending revokeFloor(to
        # =convener) must NOT be delegated to convener: a real (mocked
        # here) convener trivially echoes a delegated control event back
        # unchanged, roundHistory parameters and all: if the router then
        # delivered that "approved" event to its target -- convener again
        # -- convener would see the same roundHistory marker and treat the
        # delivery as a brand-new delegation request, echoing forever.
        # Regression test for exactly that hang.
        self.conv = ConversationState(conv_id="conv-1")
        calls = {"count": 0}

        def deliver(target_url, sent_envelope, timeout):
            calls["count"] += 1
            self.assertLess(calls["count"], 20, "runaway delegate/deliver ping-pong to convener")
            sent_event = sent_envelope["openFloor"]["events"][0]
            event_type = sent_event["eventType"]
            if target_url != "http://localhost:8199/":
                return []
            if event_type == "invite":
                return [{"eventType": "acceptInvite"}]
            if event_type == "getManifests":
                return publish_manifests_reply(is_convener=True)
            if "roundHistory" in (sent_event.get("parameters") or {}):
                # Trivial echo, exactly like convener.py's real delegated
                # control-event handling.
                return [sent_event]
            return []

        in_env = envelope(
            "tag:human",
            [{"eventType": "invite", "to": {"speakerUri": "tag:convener", "serviceUrl": "http://localhost:8199/"}}],
        )

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertTrue(self.conv.get_conversant("tag:convener").is_convener)
        self.assertFalse(self.conv.get_conversant("tag:convener").floor_granted)
        # The convener manages the floor and never holds it: no grantFloor or
        # revokeFloor is ever sent to it or reported (it used to get both).
        floor_events = [e for e in executed if e.get("eventType") in ("grantFloor", "revokeFloor")]
        self.assertEqual(floor_events, [])

    def test_a_convener_invited_after_agents_revokes_them_but_not_itself(self):
        self.conv = ConversationState(conv_id="conv-2")
        sent = []

        def deliver(target_url, sent_envelope, timeout):
            event = sent_envelope["openFloor"]["events"][0]
            sent.append((target_url, event["eventType"]))
            if event["eventType"] == "invite":
                return [{"eventType": "acceptInvite"}]
            if event["eventType"] == "getManifests":
                return publish_manifests_reply(is_convener=target_url == "http://localhost:8199/")
            return []

        router.process_envelope(self.conv, envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:agent", "serviceUrl": "http://localhost:8301/"}}]),
            FLOOR_MANAGER_IDENTITY, deliver)
        router.process_envelope(self.conv, envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:convener", "serviceUrl": "http://localhost:8199/"}}]),
            FLOOR_MANAGER_IDENTITY, deliver)

        to_convener = [t for url, t in sent if url == "http://localhost:8199/" and t in ("grantFloor", "revokeFloor")]
        self.assertEqual(to_convener, [])
        self.assertIn(("http://localhost:8301/", "revokeFloor"), sent)  # the agent invited earlier
        self.assertFalse(self.conv.get_conversant("tag:agent").floor_granted)


class ConvenerPresentTests(unittest.TestCase):
    """Convener detection itself lands in Phase 2, but the router already
    supports the convener-present column -- test it directly by setting
    conv.convener_speaker_uri, so no rewrite is needed later."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        self.conv.convener_speaker_uri = "tag:convener"
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        self.conv.get_conversant("tag:market").floor_granted = True

    def test_grant_floor_is_delegated_not_applied_directly(self):
        deliver = FakeDeliver()  # convener returns nothing -> no-op
        in_env = envelope(
            "tag:human",
            [{"eventType": "grantFloor", "to": {"speakerUri": "tag:skeptic", "serviceUrl": "http://localhost:8206/"}}],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        called_urls = {url for url, _ in deliver.calls}
        self.assertEqual(called_urls, {"http://localhost:8199/"})  # went to convener, not applied/delivered directly

    def test_convener_returned_events_are_executed(self):
        deliver = FakeDeliver(replies={
            "http://localhost:8199/": [{"eventType": "revokeFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        })
        in_env = envelope(
            "tag:human",
            [{"eventType": "grantFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        )

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertFalse(self.conv.get_conversant("tag:market").floor_granted)

    def test_utterance_gets_courtesy_copied_to_convener(self):
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("evaluate this idea", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        called_urls = {url for url, _ in deliver.calls}
        self.assertIn("http://localhost:8199/", called_urls)

    def test_convener_courtesy_copy_receives_conversant_roster_and_round_context(self):
        # A fresh human utterance captures the question and starts the round
        # (clearing any prior round_history, since it's a NEW question).
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("what about risk?", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        convener_calls = [c for c in deliver.calls if c[0] == "http://localhost:8199/"]
        self.assertTrue(convener_calls)
        sent_event = convener_calls[0][1]["openFloor"]["events"][0]
        self.assertEqual(sent_event["parameters"]["roundHistory"], [])
        self.assertEqual(sent_event["parameters"]["roundQuestion"], "what about risk?")
        conversants = convener_calls[0][1]["openFloor"]["conversation"]["conversants"]
        self.assertTrue(any(c["identification"]["speakerUri"] == "tag:market" for c in conversants))

    def test_specialist_reply_is_recorded_and_seen_by_convener_on_its_own_courtesy_copy(self):
        # market replies while holding the floor; by the time ITS reply is
        # reprocessed and courtesy-copied to convener, convener should see
        # itself already reflected in roundHistory/roundTurnOrder.
        self.conv.get_conversant("tag:market").floor_granted = True
        deliver = FakeDeliver(replies={
            "http://localhost:8200/": [utterance_event("TAM is $1B", "tag:market")],
        })
        in_env = envelope("tag:human", [utterance_event("what about risk?", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        convener_calls = [c for c in deliver.calls if c[0] == "http://localhost:8199/"]
        # Second courtesy copy (for market's reply) should carry the recorded turn.
        self.assertGreaterEqual(len(convener_calls), 2)
        second_call_params = convener_calls[1][1]["openFloor"]["events"][0]["parameters"]
        self.assertEqual(second_call_params["roundHistory"][0]["text"], "TAM is $1B")
        self.assertIn("tag:market", second_call_params["roundTurnOrder"])
        self.assertEqual(second_call_params["roundQuestion"], "what about risk?")

    def test_accept_invite_from_a_newly_invited_specialist_reaches_the_convener(self):
        # acceptInvite has no courtesy-copy mechanism of its own (unlike
        # utterance) -- it's Pass-Through-Always, and convener is just
        # another conversant on that broadcast, so it must NOT be excluded
        # here the way it is for utterance. Otherwise convener never learns
        # that a specialist it asked to be invited actually accepted.
        invite_event = {"eventType": "invite", "to": {"speakerUri": "tag:funding", "serviceUrl": "http://localhost:8204/"}}
        calls = []

        def deliver(target_url, sent_envelope, timeout):
            calls.append((target_url, sent_envelope))
            if target_url == "http://localhost:8199/":
                # Convener is registered, so the invite itself is delegated
                # to it first (per DELEGATABLE_CONTROL) -- approve it as-is
                # exactly once so it actually gets executed and delivered
                # to the invitee; convener has nothing further to add to
                # anything else it's asked about (the later revokeFloor
                # delegation, or this same acceptInvite broadcast).
                sent_event = sent_envelope["openFloor"]["events"][0]
                if sent_event.get("eventType") == "invite":
                    return [invite_event]
                return []
            if target_url == "http://localhost:8204/":
                return [{"eventType": "acceptInvite"}]
            return []

        in_env = envelope("tag:human", [invite_event])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        convener_calls = [c for c in calls if c[0] == "http://localhost:8199/"]
        accept_invite_calls = [
            c for c in convener_calls
            if c[1]["openFloor"]["events"][0].get("eventType") == "acceptInvite"
        ]
        self.assertEqual(len(accept_invite_calls), 1)

    def test_utterance_still_excludes_convener_from_the_plain_broadcast(self):
        # Regression guard for the exclusion now being conditional on event
        # type: utterance must still skip convener in resolve_pass_through_
        # targets (it gets the richer courtesy-copy instead, see
        # test_utterance_gets_courtesy_copied_to_convener) -- it must not
        # ALSO receive the plain broadcast copy.
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("evaluate this idea", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        broadcast_calls = [
            c for c in deliver.calls
            if c[0] == "http://localhost:8199/" and c[1]["openFloor"]["events"][0].get("eventType") == "utterance"
            and "roundHistory" not in (c[1]["openFloor"]["events"][0].get("parameters") or {})
        ]
        self.assertEqual(broadcast_calls, [])


class OnProgressTests(unittest.TestCase):
    """on_progress is an optional live-status hook: every real delivery
    call must report "working" immediately before and "idle" immediately
    after, in matched pairs, so a streaming caller (flask_gateway.py) can
    surface real per-conversant activity instead of only a final result."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        self.conv.add_conversant("tag:skeptic", "http://localhost:8206/", "Devil's Advocate")

    def _record_progress(self):
        events = []
        lock = threading.Lock()

        def on_progress(speaker_uri, service_url, status):
            with lock:
                events.append((speaker_uri, service_url, status))

        return events, on_progress

    def test_pass_through_broadcast_reports_working_then_idle_per_target(self):
        self.conv.get_conversant("tag:market").floor_granted = True
        deliver = FakeDeliver()
        events, on_progress = self._record_progress()
        in_env = envelope("tag:market", [utterance_event("TAM is $1B", "tag:market")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver, on_progress=on_progress)

        skeptic_events = [e for e in events if e[1] == "http://localhost:8206/"]
        self.assertEqual(skeptic_events, [
            ("tag:skeptic", "http://localhost:8206/", "working"),
            ("tag:skeptic", "http://localhost:8206/", "idle"),
        ])

    def test_idle_is_reported_even_when_delivery_raises(self):
        def raising_deliver(target_url, sent_envelope, timeout):
            raise ConnectionError("agent unreachable")

        events, on_progress = self._record_progress()
        in_env = envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:newagent", "serviceUrl": "http://localhost:8299/"}},
        ])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, raising_deliver, on_progress=on_progress)

        new_agent_events = [e for e in events if e[1] == "http://localhost:8299/"]
        self.assertIn(("tag:newagent", "http://localhost:8299/", "idle"), new_agent_events)

    def test_omitting_on_progress_does_not_break_processing(self):
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])

        # No on_progress kwarg at all -- must behave exactly as before.
        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(len(executed), 1)


class DeliveryRetryTests(unittest.TestCase):
    """A single transient delivery failure must not silently lose a
    conversant's whole turn -- confirmed live: a momentary agent hiccup
    made it look like a team member's results just never showed up, with
    nothing logged to explain why."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        self.conv.add_conversant("tag:skeptic", "http://localhost:8206/", "Devil's Advocate")
        self.conv.get_conversant("tag:market").floor_granted = True

    def test_transient_failure_then_success_is_retried_and_recovers(self):
        calls = []

        def flaky_deliver(target_url, sent_envelope, timeout):
            calls.append(target_url)
            if target_url == "http://localhost:8206/" and len(calls) == 1:
                raise ConnectionError("connection reset")
            return []

        in_env = envelope("tag:market", [utterance_event("my analysis", "tag:market")])
        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, flaky_deliver)

        self.assertEqual(calls.count("http://localhost:8206/"), 2)

    def test_persistent_failure_gives_up_after_one_retry(self):
        calls = []

        def always_fails(target_url, sent_envelope, timeout):
            calls.append(target_url)
            raise ConnectionError("connection reset")

        in_env = envelope("tag:market", [utterance_event("my analysis", "tag:market")])
        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, always_fails)

        self.assertEqual(calls.count("http://localhost:8206/"), 2)
        # Delivery failure must never abort the round -- the sender's own
        # utterance is still reported executed even though the broadcast
        # to skeptic ultimately failed.
        self.assertEqual(len(executed), 1)

    def test_timeout_gives_up_immediately_without_retrying(self):
        # A timeout means the full `timeout` was already spent waiting once
        # -- retrying would silently double that wait for no benefit, so a
        # genuine timeout must NOT be retried (unlike a fast connection
        # error, which is retried once).
        calls = []

        def always_times_out(target_url, sent_envelope, timeout):
            calls.append(target_url)
            raise TimeoutError("timed out")

        in_env = envelope("tag:market", [utterance_event("my analysis", "tag:market")])
        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, always_times_out)

        self.assertEqual(calls.count("http://localhost:8206/"), 1)
        self.assertEqual(len(executed), 1)

    def test_wrapped_timeout_reason_is_still_detected_as_a_timeout(self):
        # Mirrors urllib.error.URLError's shape for a connect-phase timeout:
        # the TimeoutError is wrapped in another exception's .reason, not
        # raised directly.
        calls = []

        class _WrappedTimeout(Exception):
            def __init__(self):
                super().__init__("wrapped timeout")
                self.reason = TimeoutError("timed out")

        def always_times_out(target_url, sent_envelope, timeout):
            calls.append(target_url)
            raise _WrappedTimeout()

        in_env = envelope("tag:market", [utterance_event("my analysis", "tag:market")])
        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, always_times_out)

        self.assertEqual(calls.count("http://localhost:8206/"), 1)


class RequestFloorSubjectTests(unittest.TestCase):
    """requestFloor grants the conversant it's FOR -- the requester, or
    another conversant it names -- not whoever it's addressed to (OFP 1.1.1
    sections 1.19 / 0.4.4; the spec's own example addresses the convener)."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:sentinel", "http://localhost:8307/")
        self.conv.add_conversant("tag:market", "http://localhost:8200/")
        for c in self.conv.conversants.values():
            c.floor_granted = False

    def _granted_to(self, executed):
        return [(e.get("to") or {}).get("speakerUri") for e in executed if e.get("eventType") == "grantFloor"]

    def test_no_convener_no_to_grants_the_requester(self):
        executed = router.process_envelope(self.conv, envelope("tag:sentinel", [{"eventType": "requestFloor"}]),
                                           FLOOR_MANAGER_IDENTITY, FakeDeliver())
        self.assertEqual(self._granted_to(executed), ["tag:sentinel"])
        self.assertTrue(self.conv.get_conversant("tag:sentinel").floor_granted)

    def test_on_behalf_of_another_conversant_grants_that_conversant(self):
        executed = router.process_envelope(self.conv, envelope("tag:sentinel", [
            {"eventType": "requestFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}},
        ]), FLOOR_MANAGER_IDENTITY, FakeDeliver())
        self.assertEqual(self._granted_to(executed), ["tag:market"])

    def test_addressed_to_the_convener_is_delegated_and_grants_the_requester(self):
        self.conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        self.conv.convener_speaker_uri = "tag:convener"
        delegated = []

        def convener_approves(target_url, sent_envelope, timeout):
            sent = sent_envelope["openFloor"]["events"][0]
            if target_url == "http://localhost:8199/" and sent["eventType"] == "requestFloor":
                delegated.append(sent)
                return [{k: v for k, v in sent.items() if k != "parameters"}]
            return []

        executed = router.process_envelope(self.conv, envelope("tag:sentinel", [
            {"eventType": "requestFloor", "to": {"speakerUri": "tag:convener", "serviceUrl": "http://localhost:8199/"}},
        ]), FLOOR_MANAGER_IDENTITY, convener_approves)

        self.assertEqual(len(delegated), 1)  # the convener decided, per the routing table
        self.assertEqual(self._granted_to(executed), ["tag:sentinel"])  # not the convener it was addressed to

    def test_convener_decides_a_request_on_its_reason(self):
        # The sentinel handshake: the request is delegated (and reported
        # once, with its reason); the convener answers with its own
        # grantFloor, which is delivered to the requester -- whose reply
        # (the held alert) then goes out as from a floor holder.
        self.conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        self.conv.convener_speaker_uri = "tag:convener"

        def deliver(target_url, sent_envelope, timeout):
            sent = sent_envelope["openFloor"]["events"][0]
            if target_url == "http://localhost:8199/" and sent["eventType"] == "requestFloor":
                return [{"eventType": "grantFloor", "to": sent["to"], "reason": sent.get("reason")}]
            if target_url == "http://localhost:8307/" and sent["eventType"] == "grantFloor":
                return [utterance_event("Allergy alert: pesto", "tag:sentinel")]
            return []

        executed = router.process_envelope(self.conv, envelope("tag:sentinel", [
            {"eventType": "requestFloor", "to": {"speakerUri": "tag:sentinel"}, "reason": "detected an issue: allergen conflict"},
        ]), FLOOR_MANAGER_IDENTITY, deliver)

        rows = [(e["eventType"], e.get("_floorManagerFrom"), e.get("reason")) for e in executed if e["eventType"] != "utterance"]
        self.assertEqual(rows[:2], [
            ("requestFloor", "tag:sentinel", "detected an issue: allergen conflict"),
            ("grantFloor", "tag:convener", "detected an issue: allergen conflict"),
        ])
        speakers = [e["parameters"]["dialogEvent"]["speakerUri"] for e in executed if e.get("eventType") == "utterance"]
        self.assertEqual(speakers, ["tag:sentinel"])

    def test_convener_is_told_who_asked_for_the_floor_because_of_an_answer(self):
        # so it can hold back its own question to the user until they've spoken
        self.conv.add_conversant("tag:convener", "http://localhost:8199/")
        self.conv.convener_speaker_uri = "tag:convener"
        self.conv.get_conversant("tag:market").floor_granted = True
        told = []

        def deliver(target_url, sent_envelope, timeout):
            sent = sent_envelope["openFloor"]["events"][0]
            if target_url == "http://localhost:8199/" and sent["eventType"] == "utterance":
                told.append(sent["parameters"].get("pendingFloorRequests"))
            if target_url == "http://localhost:8307/" and sent["eventType"] == "utterance" and "pesto" in str(sent):
                return [{"eventType": "requestFloor", "to": {"speakerUri": "tag:sentinel"}}]
            return []

        for text in ("Monday: pesto pasta", "Monday: soup"):
            self.conv.get_conversant("tag:market").floor_granted = True
            router.process_envelope(self.conv, envelope("tag:market", [utterance_event(text, "tag:market")]),
                                    FLOOR_MANAGER_IDENTITY, deliver)
        self.assertEqual(told, [["tag:sentinel"], None])

    def test_request_then_utterance_in_one_reply_gets_the_utterance_through(self):
        # The sentinel pattern: an agent without the floor replies with
        # [requestFloor, utterance]; the grant lands before the utterance is
        # checked, so it's broadcast instead of ignored.
        self.conv.add_conversant("tag:skeptic", "http://localhost:8206/")
        self.conv.get_conversant("tag:market").floor_granted = True

        def deliver(target_url, sent_envelope, timeout):
            sent = sent_envelope["openFloor"]["events"][0]
            # like the real sentinel: alert only about the market's menu
            if target_url == "http://localhost:8307/" and sent["eventType"] == "utterance" \
                    and sent["parameters"]["dialogEvent"]["speakerUri"] == "tag:market":
                return [{"eventType": "requestFloor"}, utterance_event("Allergy alert: pesto", "tag:sentinel")]
            return []

        executed = router.process_envelope(self.conv, envelope("tag:market", [utterance_event("Monday: pesto pasta", "tag:market")]),
                                           FLOOR_MANAGER_IDENTITY, deliver)
        speakers = [e["parameters"]["dialogEvent"]["speakerUri"] for e in executed if e.get("eventType") == "utterance"]
        self.assertIn("tag:sentinel", speakers)


class TurnCapWithConvenerTests(unittest.TestCase):
    """With a convener registered, the convener decides when a speaker's
    floor closes; the floor manager's own one-reply cap stays out of it, so
    each reply gets exactly one revoke -- the convener's."""

    def test_reply_is_revoked_once_by_the_convener(self):
        conv = ConversationState(conv_id="conv-1")
        conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        conv.convener_speaker_uri = "tag:convener"
        for uri, url in [("tag:market", "http://localhost:8200/"), ("tag:skeptic", "http://localhost:8206/"), ("tag:funding", "http://localhost:8204/")]:
            conv.add_conversant(uri, url)
        conv.get_conversant("tag:market").floor_granted = True

        def deliver(target_url, sent_envelope, timeout):
            sent = sent_envelope["openFloor"]["events"][0]
            if target_url == "http://localhost:8199/" and sent["eventType"] == "utterance":
                return [{"eventType": "revokeFloor", "to": {"speakerUri": sent["parameters"]["dialogEvent"]["speakerUri"]}}]
            return []

        executed = router.process_envelope(conv, envelope("tag:market", [utterance_event("TAM is $1B", "tag:market")]),
                                           FLOOR_MANAGER_IDENTITY, deliver)

        revokes = [e.get("_floorManagerFrom") for e in executed if e.get("eventType") == "revokeFloor"]
        self.assertEqual(revokes, ["tag:convener"])
        self.assertFalse(conv.get_conversant("tag:market").floor_granted)
        self.assertFalse(conv.get_conversant("tag:market").turn_capped)


class ReportedFromTests(unittest.TestCase):
    """Every reported event carries _floorManagerFrom (who originated it),
    for a client's from/to event log -- and nothing delivered to a
    conversant does."""

    def _from(self, executed, event_type, to_speaker=None):
        for e in executed:
            if e.get("eventType") == event_type and (to_speaker is None or (e.get("to") or {}).get("speakerUri") == to_speaker):
                return e.get("_floorManagerFrom")
        self.fail(f"no {event_type} reported")

    def test_human_invite_and_floor_managers_own_grant(self):
        conv = ConversationState(conv_id="conv-1")
        executed = router.process_envelope(conv, envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}},
        ]), FLOOR_MANAGER_IDENTITY, FakeDeliver())

        self.assertEqual(self._from(executed, "invite"), "tag:human")
        # no convener -> the floor manager grants on its own
        self.assertEqual(self._from(executed, "grantFloor"), FLOOR_MANAGER_IDENTITY["speakerUri"])

    def test_utterance_is_from_its_speaker_and_turn_cap_revoke_from_floor_manager(self):
        conv = ConversationState(conv_id="conv-1")
        for uri, url in [("tag:market", "http://localhost:8200/"), ("tag:skeptic", "http://localhost:8206/"), ("tag:funding", "http://localhost:8204/")]:
            conv.add_conversant(uri, url)
        deliver = FakeDeliver(replies={"http://localhost:8200/": [utterance_event("TAM is $1B", "tag:market")]})

        executed = router.process_envelope(conv, envelope("tag:human", [utterance_event("go", "tag:human")]), FLOOR_MANAGER_IDENTITY, deliver)

        speakers = {e["parameters"]["dialogEvent"]["speakerUri"]: e.get("_floorManagerFrom") for e in executed if e.get("eventType") == "utterance"}
        self.assertEqual(speakers, {"tag:human": "tag:human", "tag:market": "tag:market"})
        self.assertEqual(self._from(executed, "revokeFloor", "tag:market"), FLOOR_MANAGER_IDENTITY["speakerUri"])

    def test_convener_decisions_are_from_the_convener(self):
        conv = ConversationState(conv_id="conv-1")
        conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        conv.convener_speaker_uri = "tag:convener"
        conv.add_conversant("tag:market", "http://localhost:8200/")
        deliver = FakeDeliver(replies={
            "http://localhost:8199/": [{"eventType": "grantFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}}],
        })

        executed = router.process_envelope(conv, envelope("tag:human", [utterance_event("go", "tag:human")]), FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(self._from(executed, "grantFloor"), "tag:convener")

    def test_request_the_convener_approves_unchanged_stays_the_senders(self):
        conv = ConversationState(conv_id="conv-1")
        conv.add_conversant("tag:convener", "http://localhost:8199/", "Convener")
        conv.convener_speaker_uri = "tag:convener"
        conv.add_conversant("tag:market", "http://localhost:8200/")

        def echo(target_url, sent_envelope, timeout):
            sent = sent_envelope["openFloor"]["events"][0]
            if target_url == "http://localhost:8199/":
                return [{"eventType": sent["eventType"], "to": sent["to"]}]
            return []

        executed = router.process_envelope(conv, envelope("tag:human", [
            {"eventType": "grantFloor", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}},
        ]), FLOOR_MANAGER_IDENTITY, echo)

        grant = next(e for e in executed if e.get("eventType") == "grantFloor")
        self.assertEqual(grant["_floorManagerFrom"], "tag:human")
        self.assertEqual(grant["_floorManagerVia"], "tag:convener")

    def test_delivered_events_carry_no_report_keys(self):
        conv = ConversationState(conv_id="conv-1")
        deliver = FakeDeliver()
        router.process_envelope(conv, envelope("tag:human", [
            {"eventType": "invite", "to": {"speakerUri": "tag:market", "serviceUrl": "http://localhost:8200/"}},
        ]), FLOOR_MANAGER_IDENTITY, deliver)

        for _, sent in deliver.calls:
            for e in sent["openFloor"]["events"]:
                self.assertFalse([k for k in e if k.startswith("_floorManager")], e)


class OnEventTests(unittest.TestCase):
    """on_event fires the moment each event is finalized into `executed`,
    not after the whole round -- so a streaming caller can show each
    conversant's response as it arrives instead of batching until the end."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:market", "http://localhost:8200/", "Market Validator")
        self.conv.add_conversant("tag:skeptic", "http://localhost:8206/", "Devil's Advocate")

    def test_on_event_receives_exactly_the_events_returned(self):
        deliver = FakeDeliver(replies={
            "http://localhost:8200/": [utterance_event("TAM is $1B", "tag:market")],
        })
        seen = []
        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])
        self.conv.get_conversant("tag:market").floor_granted = True

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver, on_event=seen.append)

        self.assertEqual(seen, executed)
        self.assertEqual(len(seen), 2)  # the human's utterance, then market's reply

    def test_self_revoke_is_finalized_after_its_own_triggering_utterance(self):
        # With >2 non-convener conversants, a specialist's own reply
        # triggers a synchronous self-revoke (see process_envelope) so
        # cross-talk can't cascade. That revoke must not be finalized/
        # streamed BEFORE the utterance that triggered it -- a streaming
        # client (web-floor's app.js) finalizes/shows events in the order
        # it receives them, and has a real "don't show an utterance from an
        # already-revoked speaker" guard for a different, legitimate case (a
        # stale reply arriving after that speaker was revoked for some
        # other reason). If the revoke streamed first, that guard would
        # wrongly suppress the very reply that caused it -- confirmed live:
        # every >2-specialist reply vanished from conversation history
        # while still showing in the raw event log.
        self.conv.add_conversant("tag:funding", "http://localhost:8204/", "Funding Strategist")
        self.conv.get_conversant("tag:market").floor_granted = True
        deliver = FakeDeliver(replies={
            "http://localhost:8200/": [utterance_event("TAM is $1B", "tag:market")],
        })
        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        market_utterance_index = next(
            i for i, e in enumerate(executed)
            if e.get("eventType") == "utterance"
            and (e.get("parameters", {}).get("dialogEvent", {}) or {}).get("speakerUri") == "tag:market"
        )
        market_revoke_index = next(
            i for i, e in enumerate(executed)
            if e.get("eventType") == "revokeFloor" and e.get("to", {}).get("speakerUri") == "tag:market"
        )
        self.assertLess(market_utterance_index, market_revoke_index)

    def test_on_event_fires_per_event_not_only_at_the_end(self):
        # Regardless of how many conversants ultimately answer, each
        # finalized event must be observable as its own callback -- this is
        # what lets a streaming caller render responses incrementally.
        self.conv.add_conversant("tag:funding", "http://localhost:8204/", "Funding Strategist")
        deliver = FakeDeliver()
        call_order = []

        def on_event(event):
            call_order.append(event.get("eventType"))

        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])
        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver, on_event=on_event)

        self.assertEqual(call_order, ["utterance"])

    def test_omitting_on_event_does_not_break_processing(self):
        deliver = FakeDeliver()
        in_env = envelope("tag:human", [utterance_event("go", "tag:human")])

        executed = router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        self.assertEqual(len(executed), 1)


class FloorHolderResumeTests(unittest.TestCase):
    """When an agent returns a transient "floor holder" status instead of its
    answer, the router streams that status via on_event immediately and
    re-requests the finished answer with a resume event (which never enters
    the routing table)."""

    def setUp(self):
        self.conv = ConversationState(conv_id="conv-1")
        self.conv.add_conversant("tag:nutri", "http://localhost:8302/", "Nutrition")
        self.conv.get_conversant("tag:nutri").floor_granted = True

    @staticmethod
    def _floor_holder_event():
        return {
            "eventType": "utterance",
            "parameters": {"dialogEvent": {"speakerUri": "tag:nutri", "features": {
                "text": {"tokens": [{"value": "checking the nutrition levels"}]},
                "floorHolder": {"tokens": [{"value": "true"}]},
            }}},
        }

    def test_floor_holder_is_streamed_live_then_the_answer_is_re_requested(self):
        calls = []

        def deliver(url, sent_env, timeout):
            events = sent_env["openFloor"]["events"]
            feats = ((events[0].get("parameters", {}) or {}).get("dialogEvent", {}) or {}).get("features", {}) or {}
            is_resume = "resumeAfterFloorHolder" in feats
            calls.append(("resume" if is_resume else "initial", url))
            if is_resume:
                self.assertEqual(feats["resumeAfterFloorHolder"]["tokens"][0]["value"], "conv-1")
                return [utterance_event("640 kcal, 44g protein", "tag:nutri")]
            return [self._floor_holder_event()]

        seen = []
        in_env = envelope("tag:human", [utterance_event("check nutrition", "tag:human")])
        executed = router.process_envelope(
            self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver, on_event=seen.append
        )

        # Exactly two deliveries to the agent: the question, then the resume.
        self.assertEqual(calls, [("initial", "http://localhost:8302/"), ("resume", "http://localhost:8302/")])

        # The floor holder was streamed live (on_event) but is NOT a finalized
        # event -- it never re-enters the table.
        streamed_holders = [
            e for e in seen
            if e.get("eventType") == "utterance"
            and "floorHolder" in ((e.get("parameters", {}) or {}).get("dialogEvent", {}) or {}).get("features", {})
        ]
        self.assertEqual(len(streamed_holders), 1)
        self.assertEqual(
            streamed_holders[0]["parameters"]["dialogEvent"]["features"]["text"]["tokens"][0]["value"],
            "checking the nutrition levels",
        )
        self.assertNotIn(streamed_holders[0], executed)

        # The real answer is finalized normally; the floor holder text is not.
        answer_texts = [
            router._extract_utterance_text(e) for e in executed if e.get("eventType") == "utterance"
        ]
        self.assertIn("640 kcal, 44g protein", answer_texts)
        self.assertNotIn("checking the nutrition levels", answer_texts)

    def test_no_floor_holder_means_no_resume_request(self):
        deliver = FakeDeliver(replies={
            "http://localhost:8302/": [utterance_event("done", "tag:nutri")],
        })
        in_env = envelope("tag:human", [utterance_event("check nutrition", "tag:human")])

        router.process_envelope(self.conv, in_env, FLOOR_MANAGER_IDENTITY, deliver)

        # One delivery only -- the resume path is marker-gated.
        self.assertEqual(len(deliver.calls), 1)


if __name__ == "__main__":
    unittest.main()
