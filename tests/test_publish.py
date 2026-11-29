import json
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock
from datetime import timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import publish  # noqa: E402
from publish import ApiError, Log, Publisher, ThreadsApi, ZernioApi, ZernioPublisher, threads_target  # noqa: E402
from qc import check_post, check_queue, load_queue, parse_time  # noqa: E402


def post(pid, at, text=None, **extra):
    return dict({"id": pid, "publish_at": at, "kind": "lesson", "text": text or "text of " + pid}, **extra)


QUIZ = post("d1-quiz", "2026-11-09T06:00:00Z", kind="quiz", poll=["to see", "to seeing"], answer="to seeing")
REVEAL = post("d2-reveal", "2026-11-10T06:15:00Z", "✅ Разбор: to seeing", kind="reveal", reply_to="d1-quiz")
LESSON = post("d1-lesson", "2026-11-09T16:00:00Z")


class FakeApi:
    def __init__(self):
        self.containers = {}
        self.posts = {}
        self.create_errors = []
        self.publish_errors = []

    def me(self):
        return {"id": "u1"}

    def create_container(self, user_id, post, image_url=None, reply_to_id=None):
        if self.create_errors:
            raise self.create_errors.pop(0)
        cid = "c%d" % (len(self.containers) + 1)
        self.containers[cid] = {"status": "FINISHED", "text": post["text"], "reply_to": reply_to_id}
        return cid

    def container_status(self, cid):
        return self.containers[cid]["status"], None

    def publish(self, user_id, cid):
        if self.publish_errors:
            raise self.publish_errors.pop(0)
        mid = "m%d" % (len(self.posts) + 1)
        self.posts[mid] = dict(self.containers[cid])
        self.containers[cid]["status"] = "PUBLISHED"
        return mid

    def permalink(self, mid):
        return "https://www.threads.com/@teacher/post/" + mid

    def recent_texts(self, user_id):
        return [(mid, p["text"]) for mid, p in self.posts.items()]


class Harness(unittest.TestCase):
    publisher = Publisher

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.tmp.name, "log.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def run_at(self, when, posts, api=None, **kwargs):
        pub = self.publisher(api or self.api, Log(self.log_path), sleep=lambda s: None,
                             clock=lambda: parse_time(when))
        return pub.run(posts, parse_time(when), **kwargs)

    def events(self):
        with open(self.log_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def outcomes(self, report):
        return {pid: outcome for pid, outcome, _ in report}


class PublisherTest(Harness):
    def setUp(self):
        super().setUp()
        self.api = FakeApi()

    def test_publishes_due_posts_only(self):
        report = self.run_at("2026-11-09T06:05:00Z", [QUIZ, LESSON])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(len(self.api.posts), 1)

    def test_reveal_replies_to_its_quiz(self):
        self.run_at("2026-11-09T06:05:00Z", [QUIZ, REVEAL])
        report = self.run_at("2026-11-10T06:20:00Z", [QUIZ, REVEAL])
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published"})
        reveal = [p for p in self.api.posts.values() if p["text"] == REVEAL["text"]][0]
        self.assertEqual(reveal["reply_to"], "m1")

    def test_second_run_does_not_post_again(self):
        self.run_at("2026-11-09T06:05:00Z", [QUIZ])
        report = self.run_at("2026-11-09T06:20:00Z", [QUIZ])
        self.assertEqual(report, [])
        self.assertEqual(len(self.api.posts), 1)

    def test_lost_log_does_not_cause_duplicate(self):
        self.run_at("2026-11-09T06:05:00Z", [QUIZ])
        os.remove(self.log_path)  # the run died before its log was committed
        report = self.run_at("2026-11-09T06:20:00Z", [QUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.events()[-1]["media_id"], "m1")

    def test_existing_container_is_reused(self):
        self.api.publish_errors.append(ApiError("timeout", status=500, transient=True))
        self.run_at("2026-11-09T06:05:00Z", [QUIZ])
        self.run_at("2026-11-09T06:20:00Z", [QUIZ])
        self.assertEqual(len(self.api.containers), 1)
        self.assertEqual(len(self.api.posts), 1)

    def test_transient_errors_retry_then_fail(self):
        for _ in range(3):
            self.api.create_errors.append(ApiError("busy", status=503, transient=True))
        outcomes = [self.outcomes(self.run_at(t, [QUIZ]))["d1-quiz"]
                    for t in ("2026-11-09T06:05:00Z", "2026-11-09T06:20:00Z", "2026-11-09T06:35:00Z")]
        self.assertEqual(outcomes, ["retry later", "retry later", "failed"])
        self.assertEqual(self.run_at("2026-11-09T06:50:00Z", [QUIZ]), [])

    def test_permanent_error_fails_at_once(self):
        self.api.create_errors.append(ApiError("Param text is too long", status=400, code=100))
        report = self.run_at("2026-11-09T06:05:00Z", [QUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "failed"})

    def test_stale_quiz_and_its_reveal_are_skipped(self):
        report = self.run_at("2026-11-10T06:20:00Z", [QUIZ, REVEAL])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "skipped", "d2-reveal": "skipped"})
        self.assertEqual(self.api.posts, {})

    def test_auth_error_stops_the_run(self):
        self.api.create_errors.append(ApiError("Error validating access token", status=400, code=190))
        with self.assertRaises(ApiError):
            self.run_at("2026-11-09T06:05:00Z", [QUIZ])
        self.assertNotIn("failed", [e["event"] for e in self.events()] if os.path.exists(self.log_path) else [])

    def test_invalid_post_fails_without_api_call(self):
        bad = post("too-long", "2026-11-09T06:00:00Z", "x" * 501)
        report = self.run_at("2026-11-09T06:05:00Z", [bad])
        self.assertEqual(self.outcomes(report), {"too-long": "failed"})
        self.assertEqual(self.api.containers, {})

    def test_per_run_limit(self):
        posts = [post("p%d" % i, "2026-11-09T06:00:00Z") for i in range(6)]
        report = self.run_at("2026-11-09T06:05:00Z", posts, max_posts=4)
        self.assertEqual(sum(1 for _, o, _ in report if o == "published"), 4)
        self.assertEqual(sum(1 for _, o, _ in report if o == "deferred"), 2)

    def test_dry_run_touches_nothing(self):
        report = self.run_at("2026-11-10T06:20:00Z", [QUIZ, REVEAL, LESSON], dry_run=True)
        self.assertFalse(os.path.exists(self.log_path))
        self.assertEqual(self.api.containers, {})
        self.assertIn("skipped", self.outcomes(report).values())


ZQUIZ = post("d1-quiz", "2026-11-09T06:00:00Z", kind="quiz", answer="B")
ZREVEAL = post("d2-reveal", "2026-11-10T06:15:00Z", "✅ Разбор вчерашнего квиза: B", kind="reveal", reply_to="d1-quiz")


class FakeZernioApi:
    """Answers like Zernio: same Idempotency-Key replays the first response."""

    def __init__(self):
        self.posts = {}
        self.replies = {}
        self.outcomes = []  # per post published now: "published", "pending", a failure category, or an ApiError
        self.keys = []
        self.updates = []
        self.retries = []
        self.deleted = []
        self.comments = {}  # platform post id -> comments under it, as the inbox returns them
        self.reply_errors = []
        self.connected = True
        self.created = 0
        self.uploads = []
        self.update_media = []

    def upload(self, path, content_type):
        self.uploads.append((path, content_type))
        return "https://media.zernio.com/temp/%d-%s" % (len(self.uploads), os.path.basename(path))

    def account(self, platform="threads"):
        if not self.connected:
            raise ApiError("no active Threads account is connected in Zernio", code="auth_expired")
        return {"_id": "acc-" + platform, "username": "esl_teacher_bro"}

    def create_post(self, account_id, post, image_url=None, idempotency_key=None, scheduled_for=None,
                    platform="threads"):
        self.keys.append(idempotency_key)
        if idempotency_key in self.replies:
            return self.replies[idempotency_key]
        self.created += 1
        zid = "z%d" % self.created
        if scheduled_for:
            target = {"platform": "threads", "status": "pending"}
            zpost = {"_id": zid, "status": "scheduled", "scheduledFor": scheduled_for[:19] + ".000Z"}
        else:
            outcome = self.outcomes.pop(0) if self.outcomes else "published"
            if isinstance(outcome, ApiError):
                raise outcome
            target = {"platform": "threads", "status": outcome}
            if outcome == "published":
                target.update(platformPostId="t" + zid, platformPostUrl="https://www.threads.com/@esl_teacher_bro/post/" + zid)
            elif outcome != "pending":
                target.update(status="failed", errorCategory=outcome, errorMessage="it broke")
            zpost = {"_id": zid, "status": "published" if outcome == "published" else "publishing"}
        target["platform"] = platform
        zpost.update(content=post["text"], image_url=image_url, platforms=[target], account=account_id)
        self.posts[zid] = zpost
        self.replies[idempotency_key] = {"post": zpost}
        return self.replies[idempotency_key]

    def update_post(self, zid, post, image_url=None, scheduled_for=None):
        self.updates.append(zid)
        self.update_media.append(image_url)
        self.posts[zid].update(content=post["text"], scheduledFor=scheduled_for)
        return {"post": self.posts[zid]}

    def fire(self, zid, status="published"):
        """Zernio's own scheduler reaching the post's time."""
        zpost = self.posts[zid]
        zpost["status"] = status
        threads_target(zpost).update(status=status, platformPostId="t" + zid,
                                     platformPostUrl="https://www.threads.com/@esl_teacher_bro/post/" + zid)

    def get_post(self, zid):
        return self.posts.get(zid, {})

    def retry_post(self, zid):
        self.retries.append(zid)
        outcome = self.outcomes.pop(0) if self.outcomes else "published"
        if isinstance(outcome, ApiError):
            raise outcome
        zpost = self.posts[zid]
        if outcome == "published":
            self.fire(zid)
        else:
            zpost["status"] = "failed"
            threads_target(zpost).update(status="failed", errorCategory=outcome, errorMessage="it broke again")
        return {"post": zpost}

    def find_published(self, account_id, text, platform="threads"):
        for zpost in self.posts.values():
            if zpost["content"] == text and threads_target(zpost)["status"] == "published":
                return zpost
        return None

    def published(self):
        return [p for p in self.posts.values() if threads_target(p)["status"] == "published"]

    def delete_post(self, zid):
        self.deleted.append(zid)
        del self.posts[zid]
        return {"message": "Post deleted"}

    def post_comments(self, post_id, account_id):
        return list(self.comments.get(post_id, []))

    def reply_to_comment(self, post_id, account_id, comment_id, text, idempotency_key=None):
        if self.reply_errors:
            raise self.reply_errors.pop(0)
        self.keys.append(idempotency_key)
        reply = {"id": "r%d" % (sum(map(len, self.comments.values())) + 1), "message": text,
                 "from": {"username": "esl_teacher_bro", "isOwner": True},
                 "url": "https://www.threads.com/@esl_teacher_bro/post/reply-to-" + post_id}
        self.comments.setdefault(post_id, []).append(reply)
        return {"commentId": reply["id"], "isReply": True}

    def owner_replies(self, post_id):
        return [c["message"] for c in self.comments.get(post_id, []) if c["from"]["isOwner"]]


class ZernioPublisherTest(Harness):
    publisher = ZernioPublisher

    def setUp(self):
        super().setUp()
        self.api = FakeZernioApi()

    def event(self, pid, kind):
        return [e for e in self.events() if e["id"] == pid and e["event"] == kind][-1]

    def test_due_post_publishes_now_and_later_one_is_scheduled(self):
        report = self.run_at("2026-11-09T06:05:00Z", [ZQUIZ, LESSON])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published", "d1-lesson": "scheduled"})
        published = self.event("d1-quiz", "published")
        self.assertEqual((published["zernio_id"], published["media_id"]), ("z1", "tz1"))
        self.assertTrue(published["permalink"].endswith("/post/z1"))
        self.assertEqual(self.api.posts["z2"]["scheduledFor"], "2026-11-09T16:00:00.000Z")

    def test_scheduled_post_is_recorded_once_zernio_publishes_it(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(self.run_at("2026-11-08T20:00:00Z", [ZQUIZ])), {"d1-quiz": "scheduled"})
        self.api.fire("z1")
        report = self.run_at("2026-11-09T10:53:00Z", [ZQUIZ])  # however late GitHub runs
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(self.api.keys, ["d1-quiz.0"])

    def test_posts_beyond_the_lookahead_wait(self):
        self.assertEqual(self.run_at("2026-11-07T23:59:00Z", [ZQUIZ]), [])
        self.assertEqual(self.api.posts, {})

    def test_reveal_is_replied_under_its_quiz_once_due(self):
        report = self.run_at("2026-11-08T12:00:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "scheduled"})  # reveal is 42 h away
        report = self.run_at("2026-11-09T05:00:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "scheduled", "d2-reveal": "waiting"})
        self.api.fire("z1")
        report = self.run_at("2026-11-09T09:00:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published", "d2-reveal": "waiting"})
        report = self.run_at("2026-11-10T06:16:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published"})
        self.assertEqual(self.api.owner_replies("tz1"), [ZREVEAL["text"]])
        self.assertEqual(list(self.api.posts), ["z1"])  # no post of its own
        published = self.event("d2-reveal", "published")
        self.assertEqual((published["media_id"], published["reply_to_media_id"]), ("r1", "tz1"))
        self.assertTrue(published["permalink"])
        self.assertEqual(self.api.keys, ["d1-quiz.0", "d2-reveal.reply"])
        self.assertEqual(self.run_at("2026-11-10T06:31:00Z", [ZQUIZ, ZREVEAL]), [])

    def grace_run(self, when, posts, **kwargs):
        pub = ZernioPublisher(self.api, Log(self.log_path), clock=lambda: parse_time(when), **kwargs)
        return pub.run(posts, parse_time(when))

    def test_delayed_runner_publishes_answer_but_skips_stale_main_post(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        late_main = post("late-main", ZREVEAL["publish_at"])
        report = self.run_at("2026-11-10T14:28:01Z", [ZQUIZ, ZREVEAL, late_main])
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published", "late-main": "skipped"})
        self.assertEqual(self.api.owner_replies("tz1"), [ZREVEAL["text"]])
        self.assertEqual(list(self.api.posts), ["z1"])
        self.assertEqual(self.run_at("2026-11-10T15:00:00Z", [ZQUIZ, ZREVEAL, late_main]), [])

    def test_reveal_older_than_one_day_is_still_skipped(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        report = self.run_at("2026-11-11T06:15:01Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d2-reveal": "skipped"})
        self.assertEqual(self.api.owner_replies("tz1"), [])

    def test_explicitly_requeued_reveal_checks_for_existing_answer(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        log = Log(self.log_path)
        log.write("d2-reveal", "skipped", error="stale: 8 h late")
        self.assertEqual(self.run_at("2026-11-10T15:00:00Z", [ZQUIZ, ZREVEAL]), [])
        self.api.comments["tz1"] = [
            {"id": "r9", "message": ZREVEAL["text"], "from": {"isOwner": True}, "url": "https://t/r9"}]
        log.write("d2-reveal", "requeued", reason="Reviewed scheduler delay")
        report = self.run_at("2026-11-10T15:01:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(report, [("d2-reveal", "published", "https://t/r9")])
        self.assertEqual(self.api.keys, ["d1-quiz.0"])
        self.assertEqual(self.event("d2-reveal", "published")["media_id"], "r9")

    def test_requeue_cannot_reopen_published_or_failed_posts(self):
        log = Log(self.log_path)
        log.write("published-item", "published", media_id="m1")
        log.write("failed-item", "failed", error="invalid content")
        for pid in ["published-item", "failed-item"]:
            log.write(pid, "requeued", reason="must not reopen")
        replayed = Log(self.log_path)
        self.assertEqual(replayed.get("published-item")["status"], "published")
        self.assertEqual(replayed.get("failed-item")["status"], "failed")

    def test_github_run_leaves_a_due_reveal_to_the_routine_first(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        grace = timedelta(minutes=45)
        report = self.grace_run("2026-11-10T06:20:00Z", [ZQUIZ, ZREVEAL], reply_grace=grace)
        self.assertEqual(report, [("d2-reveal", "waiting", "goes out under its quiz at 2026-11-10T07:00:00Z")])
        report = self.grace_run("2026-11-10T07:05:00Z", [ZQUIZ, ZREVEAL], reply_grace=grace)
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published"})  # the routine missed it

    def test_reply_already_under_the_quiz_is_recorded_not_posted_again(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.api.comments["tz1"] = [
            {"id": "c1", "message": ZREVEAL["text"], "from": {"isOwner": False}},  # someone quoting it
            {"id": "r9", "message": ZREVEAL["text"] + " \n", "from": {"isOwner": True}, "url": "https://t/r9"}]
        report = self.run_at("2026-11-10T06:16:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(report, [("d2-reveal", "published", "https://t/r9")])
        self.assertEqual(self.event("d2-reveal", "published")["media_id"], "r9")
        self.assertEqual(self.api.keys, ["d1-quiz.0"])  # no reply was sent

    def test_reply_error_is_retried_next_run_under_the_same_key(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.api.reply_errors.append(ApiError("busy", status=503, transient=True))
        first = self.run_at("2026-11-10T06:16:00Z", [ZQUIZ, ZREVEAL])
        second = self.run_at("2026-11-10T06:31:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual((self.outcomes(first), self.outcomes(second)),
                         ({"d2-reveal": "retry later"}, {"d2-reveal": "published"}))
        self.assertEqual(self.api.owner_replies("tz1"), [ZREVEAL["text"]])

    def hand_reveal_over_the_old_way(self):
        """Before reveals became replies, a reveal was scheduled in Zernio as a post of its own."""
        self.api.create_post("acc-threads", ZREVEAL, idempotency_key="d2-reveal.0", scheduled_for=ZREVEAL["publish_at"])
        Log(self.log_path).write("d2-reveal", "zernio_created", zernio_id="z2", scheduled_for=ZREVEAL["publish_at"])

    def test_reveal_scheduled_as_its_own_post_is_withdrawn_and_replied(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.hand_reveal_over_the_old_way()
        report = self.run_at("2026-11-09T09:00:00Z", [ZQUIZ, ZREVEAL])  # well before its time
        self.assertEqual(self.outcomes(report), {"d2-reveal": "waiting"})
        self.assertEqual((self.api.deleted, list(self.api.posts)), (["z2"], ["z1"]))
        self.assertEqual(self.event("d2-reveal", "zernio_discarded")["zernio_id"], "z2")
        report = self.run_at("2026-11-10T06:16:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published"})
        self.assertEqual(self.api.owner_replies("tz1"), [ZREVEAL["text"]])

    def test_reveal_already_out_as_its_own_post_is_kept(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.hand_reveal_over_the_old_way()
        self.api.fire("z2")
        report = self.run_at("2026-11-10T06:20:00Z", [ZQUIZ, ZREVEAL])
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published"})
        self.assertEqual((self.api.deleted, self.api.owner_replies("tz1")), ([], []))
        self.assertEqual(self.event("d2-reveal", "published")["zernio_id"], "z2")

    def test_replies_only_run_posts_the_reveal_and_creates_nothing(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.api.fire("z1")  # Zernio published the quiz; no run has recorded it yet
        lesson = post("d2-lesson", "2026-11-10T16:00:00Z")
        report = self.grace_run("2026-11-10T06:16:00Z", [ZQUIZ, ZREVEAL, lesson], replies_only=True)
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published", "d2-reveal": "published"})
        self.assertEqual(self.api.keys, ["d1-quiz.0", "d2-reveal.reply"])  # the lesson was left to GitHub
        self.assertEqual(self.api.owner_replies("tz1"), [ZREVEAL["text"]])

    def test_replies_only_run_never_retries_the_quiz(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.zernio_fails("z1", "platform_error")
        report = self.grace_run("2026-11-09T07:00:00Z", [ZQUIZ, ZREVEAL], replies_only=True)
        self.assertEqual(report, [("d2-reveal", "waiting", "for d1-quiz")])
        self.assertEqual((self.api.retries, self.api.keys), ([], ["d1-quiz.0"]))

    def test_key_not_allowed_to_reply_stops_without_failing_the_reveal(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.api.reply_errors.append(ApiError("insufficient_permissions", status=403))
        with self.assertRaises(ApiError):
            self.grace_run("2026-11-10T06:16:00Z", [ZQUIZ, ZREVEAL], replies_only=True)
        report = self.run_at("2026-11-10T07:30:00Z", [ZQUIZ, ZREVEAL])  # GitHub's run, with its own key
        self.assertEqual(self.outcomes(report), {"d2-reveal": "published"})

    def test_dry_run_shows_the_reveal_as_a_reply(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        report = self.run_at("2026-11-09T09:00:00Z", [ZQUIZ, ZREVEAL], dry_run=True)
        self.assertEqual(report, [("d2-reveal", "would reply", "under d1-quiz at 2026-11-10T06:15:00Z")])
        self.assertEqual(self.api.owner_replies("tz1"), [])

    def test_quiz_that_never_went_out_takes_its_reveal_down_too(self):
        self.assertEqual(self.outcomes(self.run_at("2026-11-10T06:20:00Z", [ZQUIZ, ZREVEAL])),
                         {"d1-quiz": "skipped", "d2-reveal": "skipped"})
        self.assertEqual(self.api.posts, {})

    def test_edit_before_its_time_reaches_zernio(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        edited = dict(ZQUIZ, text="Quiz text, corrected")
        self.run_at("2026-11-08T20:00:00Z", [edited])
        self.assertEqual(self.api.updates, ["z1"])
        self.assertEqual(self.api.posts["z1"]["content"], "Quiz text, corrected")
        self.run_at("2026-11-08T22:00:00Z", [edited])
        self.assertEqual(self.api.updates, ["z1"])  # nothing new to push

    def test_scheduled_post_still_not_out_after_six_hours_fails(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        report = self.run_at("2026-11-09T12:30:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "failed"})

    def test_cancelled_in_zernio_is_skipped(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.api.posts["z1"]["status"] = "cancelled"
        report = self.run_at("2026-11-08T20:00:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "skipped"})

    def test_lost_log_replays_instead_of_reposting(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        os.remove(self.log_path)
        report = self.run_at("2026-11-09T06:20:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.api.keys, ["d1-quiz.0", "d1-quiz.0"])

    def test_duplicate_conflict_is_recorded_not_reposted(self):
        self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        os.remove(self.log_path)
        self.api.replies.clear()  # the idempotency key has expired
        self.api.outcomes.append(ApiError("Duplicate content detected", status=409, transient=True))
        report = self.run_at("2026-11-09T06:20:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(len(self.api.posts), 1)

    def zernio_fails(self, zid, category, message="it broke"):
        """Zernio's scheduler reaching the post's time and failing to publish it."""
        self.api.posts[zid]["status"] = "failed"
        threads_target(self.api.posts[zid]).update(status="failed", errorCategory=category, errorMessage=message)

    def test_platform_error_is_retried_in_place(self):
        self.api.outcomes.append("platform_error")
        first = self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        second = self.run_at("2026-11-09T06:20:00Z", [ZQUIZ])
        self.assertEqual((self.outcomes(first), self.outcomes(second)),
                         ({"d1-quiz": "retry later"}, {"d1-quiz": "published"}))
        self.assertEqual((self.api.keys, self.api.retries, len(self.api.posts)), (["d1-quiz.0"], ["z1"], 1))

    def test_post_failed_while_suspended_goes_out_after_reconnecting(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.zernio_fails("z1", "auth_expired", "You cannot access the app till you log in to www.threads.com")
        self.api.connected = False
        with self.assertRaises(ApiError):  # still disconnected: the run stops, nothing is used up
            self.run_at("2026-11-09T06:20:00Z", [ZQUIZ])
        self.assertEqual((self.api.retries, self.event("d1-quiz", "zernio_created")["zernio_id"]), ([], "z1"))
        self.api.connected = True
        report = self.run_at("2026-11-09T07:30:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual((self.api.keys, self.api.retries, len(self.api.posts)), (["d1-quiz.0"], ["z1"], 1))
        self.assertEqual(self.event("d1-quiz", "published")["zernio_id"], "z1")

    def test_failed_post_is_not_retried_once_stale(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.zernio_fails("z1", "auth_expired")
        report = self.run_at("2026-11-09T12:30:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "failed"})
        self.assertEqual(self.api.retries, [])

    def test_retry_that_fails_again_counts_as_an_attempt(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.zernio_fails("z1", "platform_error")
        self.api.outcomes.extend(["platform_error"] * 3)
        outcomes = [self.outcomes(self.run_at(t, [ZQUIZ]))["d1-quiz"]
                    for t in ("2026-11-09T06:20:00Z", "2026-11-09T06:40:00Z", "2026-11-09T07:00:00Z")]
        self.assertEqual(outcomes, ["retry later", "retry later", "failed"])
        self.assertEqual(len(self.api.posts), 1)

    def test_retry_while_zernio_is_publishing_waits(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        self.zernio_fails("z1", "platform_error")
        self.api.outcomes.append(ApiError("Post is currently publishing", status=409, transient=True))
        report = self.run_at("2026-11-09T06:20:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "publishing"})

    def test_post_gone_from_zernio_is_recreated_under_a_new_key(self):
        self.run_at("2026-11-08T12:00:00Z", [ZQUIZ])
        del self.api.posts["z1"]
        report = self.run_at("2026-11-09T06:20:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(self.api.keys, ["d1-quiz.0", "d1-quiz.1"])
        self.assertEqual(self.event("d1-quiz", "published")["zernio_id"], "z2")

    def test_content_error_fails_at_once(self):
        self.api.outcomes.append("user_content")
        report = self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "failed"})

    def test_still_publishing_is_checked_next_run(self):
        self.api.outcomes.append("pending")
        report = self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "publishing"})
        self.api.fire("z1")
        report = self.run_at("2026-11-09T13:00:00Z", [ZQUIZ])  # past MAX_LATENESS, but already started
        self.assertEqual(self.outcomes(report), {"d1-quiz": "published"})
        self.assertEqual(len(self.api.posts), 1)

    def test_disconnected_account_stops_the_run(self):
        self.api.outcomes.append("auth_expired")
        with self.assertRaises(ApiError):
            self.run_at("2026-11-09T06:05:00Z", [ZQUIZ])

    def test_dry_run_shows_what_would_be_scheduled(self):
        report = self.run_at("2026-11-08T12:00:00Z", [ZQUIZ], dry_run=True)
        self.assertEqual(report, [("d1-quiz", "would schedule", "for 2026-11-09T06:00:00Z")])
        self.assertEqual(self.api.posts, {})

    def test_instagram_carousel_is_scheduled_on_its_own_account(self):
        carousel = {"id": "ig-2026-11-12-quiz", "publish_at": "2026-11-12T15:00:00Z", "kind": "quiz",
                    "text": "Caption", "images": ["media/ig/a-1.jpg", "media/ig/a-2.jpg"], "alt_text": ["q", "a"]}
        pub = ZernioPublisher(self.api, Log(self.log_path), "https://raw.example/sha/", platform="instagram",
                              clock=lambda: parse_time("2026-11-12T08:00:00Z"))
        with mock.patch.object(publish, "check_post", return_value=[]):
            report = pub.run([carousel], parse_time("2026-11-12T08:00:00Z"))
        self.assertEqual(self.outcomes(report), {"ig-2026-11-12-quiz": "scheduled"})
        zpost = self.api.posts["z1"]
        self.assertEqual((zpost["account"], threads_target(zpost)["platform"]), ("acc-instagram", "instagram"))
        self.assertEqual(zpost["image_url"], ["https://raw.example/sha/media/ig/a-1.jpg",
                                              "https://raw.example/sha/media/ig/a-2.jpg"])

    def test_instagram_reel_is_uploaded_once_and_scheduled_with_its_cover(self):
        reel = {"id": "ig-2026-11-29-calls", "publish_at": "2026-11-29T15:00:00Z", "kind": "lesson",
                "text": "Caption", "video": "media/ig/2026-11-29-calls.mp4",
                "cover": "media/ig/2026-11-29-calls-cover.jpg", "alt_text": ["question", "answer"]}

        def run(when, item):
            pub = ZernioPublisher(self.api, Log(self.log_path), "https://raw.example/sha/", platform="instagram",
                                  clock=lambda: parse_time(when))
            with mock.patch.object(publish, "check_post", return_value=[]):
                return self.outcomes(pub.run([item], parse_time(when)))

        self.assertEqual(run("2026-11-28T12:00:00Z", reel), {reel["id"]: "scheduled"})
        self.assertEqual(self.api.uploads, [(os.path.join(publish.ROOT, reel["video"]), "video/mp4")])
        self.assertEqual(self.api.posts["z1"]["image_url"], {
            "video": "https://media.zernio.com/temp/1-2026-11-29-calls.mp4",
            "cover": "https://raw.example/sha/media/ig/2026-11-29-calls-cover.jpg"})
        self.assertEqual(run("2026-11-28T20:00:00Z", reel), {reel["id"]: "scheduled"})  # nothing changed
        self.assertEqual(run("2026-11-29T09:00:00Z", dict(reel, text="Caption, edited")), {reel["id"]: "scheduled"})
        self.assertEqual((self.api.updates, self.api.update_media), (["z1"], [None]))  # the caption, not the video
        self.assertEqual(len(self.api.uploads), 1)
        self.api.fire("z1")
        self.assertEqual(run("2026-11-29T16:00:00Z", reel), {reel["id"]: "published"})

    def test_polls_are_rejected_before_any_request(self):
        report = self.run_at("2026-11-09T06:05:00Z", [QUIZ])
        self.assertEqual(self.outcomes(report), {"d1-quiz": "failed"})
        self.assertEqual(self.api.keys, [])
        self.assertTrue(any("cannot post polls" in p for p in check_post(QUIZ, backend="zernio")))
        self.assertEqual(check_post(QUIZ, backend="threads"), [])


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url, data))
        return self.responses.pop(0)

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, params))
        return self.responses.pop(0)

    def request(self, method, url, json=None, params=None, headers=None, timeout=None, data=None):
        self.calls.append((method, url, json, params, headers))
        if data is not None:
            self.sent = data.read()
        return self.responses.pop(0)


class ZernioApiTest(unittest.TestCase):
    def test_retry_request(self):
        body = {"message": "Post published successfully",
                "post": {"_id": "z1", "status": "published", "platforms": [{"platform": "threads", "status": "published"}]}}
        session = FakeSession([FakeResponse(200, body)])
        self.assertEqual(ZernioApi("sk_test", session=session).retry_post("z1"), body)
        method, url, payload, _, _ = session.calls[0]
        self.assertEqual((method, url, payload), ("POST", "https://zernio.com/api/v1/posts/z1/retry", None))

    def test_publish_request(self):
        session = FakeSession([FakeResponse(201, {"post": {"_id": "z1"}})])
        api = ZernioApi("sk_test", session=session)
        image_post = post("img", "2026-11-09T06:00:00Z", image="media/a.png", alt_text="alt",
                          topic_tag="Английский язык")
        api.create_post("acc1", image_post, "https://example.org/media/a.png", "img.0")
        method, url, body, params, headers = session.calls[0]
        self.assertEqual((method, url), ("POST", "https://zernio.com/api/v1/posts"))
        self.assertEqual(headers, {"Authorization": "Bearer sk_test", "Idempotency-Key": "img.0"})
        self.assertEqual(body["platforms"], [{"platform": "threads", "accountId": "acc1",
                                              "platformSpecificData": {"topic_tag": "Английский язык"}}])
        self.assertTrue(body["publishNow"])
        self.assertEqual(body["mediaItems"], [{"type": "image", "url": "https://example.org/media/a.png",
                                               "altText": "alt"}])

    def test_instagram_carousel_request(self):
        session = FakeSession([FakeResponse(201, {"post": {"_id": "z1"}})])
        api = ZernioApi("sk_test", session=session)
        carousel = {"id": "ig-x", "text": "Caption", "alt_text": ["question", "answer"], "first_comment": "Ответ на 2-м слайде"}
        api.create_post("acc9", carousel, ["https://r/1.jpg", "https://r/2.jpg"], "ig-x.0", "2026-11-12T15:00:00Z",
                        platform="instagram")
        body = session.calls[0][2]
        self.assertEqual(body["platforms"], [{"platform": "instagram", "accountId": "acc9",
                                              "platformSpecificData": {"firstComment": "Ответ на 2-м слайде"}}])
        self.assertEqual(body["mediaItems"], [{"type": "image", "url": "https://r/1.jpg", "altText": "question"},
                                              {"type": "image", "url": "https://r/2.jpg", "altText": "answer"}])

    def test_instagram_reel_request(self):
        session = FakeSession([FakeResponse(201, {"post": {"_id": "z1"}})])
        api = ZernioApi("sk_test", session=session)
        reel = {"id": "ig-r", "text": "Caption", "video": "media/ig/r.mp4", "cover": "media/ig/r-cover.jpg",
                "alt_text": ["question", "answer"]}
        api.create_post("acc9", reel, {"video": "https://media.zernio.com/temp/r.mp4", "cover": "https://r/r-cover.jpg"},
                        "ig-r.0", "2026-11-29T15:00:00Z", platform="instagram")
        body = session.calls[0][2]
        self.assertEqual(body["mediaItems"], [{"type": "video", "url": "https://media.zernio.com/temp/r.mp4"}])
        self.assertEqual(body["platforms"], [{"platform": "instagram", "accountId": "acc9", "platformSpecificData": {
            "shareToFeed": True, "instagramThumbnail": "https://r/r-cover.jpg"}}])

    def test_upload_goes_through_a_presigned_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.mp4")
            with open(path, "wb") as fh:
                fh.write(b"video bytes")
            slot = {"uploadUrl": "https://bucket.r2.example/temp/r.mp4?sig=1",
                    "publicUrl": "https://media.zernio.com/temp/r.mp4", "key": "temp/r.mp4", "expiresIn": 3600}
            session = FakeSession([FakeResponse(200, slot), FakeResponse(200, {})])
            self.assertEqual(ZernioApi("sk_test", session=session).upload(path, "video/mp4"), slot["publicUrl"])
        (m1, url1, body1, _, headers1), (m2, url2, _, _, headers2) = session.calls
        self.assertEqual((m1, url1), ("POST", "https://zernio.com/api/v1/media/presign"))
        self.assertEqual(body1, {"filename": "r.mp4", "contentType": "video/mp4", "size": 11})
        self.assertEqual(headers1["Authorization"], "Bearer sk_test")
        self.assertEqual((m2, url2, headers2), ("PUT", slot["uploadUrl"], {"Content-Type": "video/mp4"}))
        self.assertEqual(session.sent, b"video bytes")

    def test_a_refused_upload_is_retried_later_not_an_auth_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.mp4")
            open(path, "wb").close()
            slot = {"uploadUrl": "https://bucket.r2.example/x", "publicUrl": "https://media.zernio.com/x"}
            api = ZernioApi("sk_test", session=FakeSession([FakeResponse(200, slot), FakeResponse(403, {})]))
            with self.assertRaises(ApiError) as ctx:
                api.upload(path, "video/mp4")
        self.assertEqual((ctx.exception.transient, ctx.exception.auth), (True, False))

    def test_scheduled_request_and_update(self):
        session = FakeSession([FakeResponse(201, {"post": {"_id": "z1"}}), FakeResponse(200, {"post": {"_id": "z1"}})])
        api = ZernioApi("sk_test", session=session)
        text_post = post("t1", "2026-11-09T06:00:00Z", "Hello")
        api.create_post("acc1", text_post, None, "t1.0", "2026-11-09T06:00:00Z")
        body = session.calls[0][2]
        self.assertEqual(body["scheduledFor"], "2026-11-09T06:00:00Z")
        self.assertNotIn("publishNow", body)
        api.update_post("z1", dict(text_post, text="Hello!"), None, "2026-11-09T06:00:00Z")
        method, url, body = session.calls[1][:3]
        self.assertEqual((method, url, body), ("PUT", "https://zernio.com/api/v1/posts/z1",
                                               {"content": "Hello!", "scheduledFor": "2026-11-09T06:00:00Z"}))

    def test_reply_under_a_post_and_delete_requests(self):
        session = FakeSession([FakeResponse(200, {"success": True, "data": {"commentId": "c1", "isReply": True}}),
                               FakeResponse(200, {"message": "Post deleted"})])
        api = ZernioApi("sk_test", session=session)
        self.assertEqual(api.reply_to_comment("tz1", "acc1", None, "Ответ", idempotency_key="d2-reveal.reply"),
                         {"commentId": "c1", "isReply": True})
        method, url, body, _, headers = session.calls[0]
        self.assertEqual((method, url, body), ("POST", "https://zernio.com/api/v1/inbox/comments/tz1",
                                               {"accountId": "acc1", "message": "Ответ"}))
        self.assertEqual(headers["Idempotency-Key"], "d2-reveal.reply")
        api.delete_post("z2")
        self.assertEqual(session.calls[1][:2], ("DELETE", "https://zernio.com/api/v1/posts/z2"))

    def test_error_classification(self):
        cases = [(500, True, False), (429, True, False), (409, True, False), (400, False, False), (401, False, True),
                 (403, False, True)]
        for status, transient, auth in cases:
            api = ZernioApi("sk_test", session=FakeSession([FakeResponse(status, {"error": "x"})]))
            with self.assertRaises(ApiError) as ctx:
                api.get_post("z1")
            self.assertEqual((ctx.exception.transient, ctx.exception.auth), (transient, auth), status)

    def test_missing_key_matters_only_when_something_is_due(self):
        with tempfile.TemporaryDirectory() as tmp:
            pub = ZernioPublisher(ZernioApi("", session=FakeSession([])), Log(os.path.join(tmp, "log.jsonl")))
            self.assertEqual(pub.run([ZQUIZ], parse_time("2026-11-07T06:00:00Z")), [])  # beyond the lookahead
            with self.assertRaises(ApiError) as ctx:
                pub.run([ZQUIZ], parse_time("2026-11-09T06:05:00Z"))
            self.assertTrue(ctx.exception.auth)

    def test_disconnected_account_is_an_auth_error(self):
        body = {"accounts": [{"_id": "a1", "platform": "threads", "username": "u", "needsReconnection": True}]}
        api = ZernioApi("sk_test", session=FakeSession([FakeResponse(200, body)]))
        with self.assertRaises(ApiError) as ctx:
            api.threads_account()
        self.assertTrue(ctx.exception.auth)


class ThreadsApiTest(unittest.TestCase):
    def test_poll_and_reply_parameters(self):
        session = FakeSession([FakeResponse(200, {"id": "c1"})])
        api = ThreadsApi("TOKEN", session=session)
        api.create_container("u1", dict(QUIZ, topic_tag="Английский язык"), reply_to_id="m9")
        method, url, data = session.calls[0]
        self.assertEqual(url, "https://graph.threads.com/v1.0/u1/threads")
        self.assertEqual(data["media_type"], "TEXT")
        self.assertEqual(json.loads(data["poll_attachment"]), {"option_a": "to see", "option_b": "to seeing"})
        self.assertEqual(data["reply_to_id"], "m9")
        self.assertEqual(data["topic_tag"], "Английский язык")

    def test_image_parameters(self):
        session = FakeSession([FakeResponse(200, {"id": "c1"})])
        api = ThreadsApi("TOKEN", session=session)
        api.create_container("u1", post("img", "2026-11-09T06:00:00Z", image="media/a.png", alt_text="alt"),
                             image_url="https://example.org/media/a.png")
        data = session.calls[0][2]
        self.assertEqual((data["media_type"], data["image_url"], data["alt_text"]),
                         ("IMAGE", "https://example.org/media/a.png", "alt"))

    def test_error_classification(self):
        cases = [
            (FakeResponse(500, {"error": {"message": "boom"}}), True, False),
            (FakeResponse(429, {"error": {"message": "slow down"}}), True, False),
            (FakeResponse(400, {"error": {"message": "bad param", "code": 100}}), False, False),
            (FakeResponse(400, {"error": {"message": "expired", "code": 190}}), False, True),
            (FakeResponse(400, {"error": {"message": "hiccup", "code": 2, "is_transient": True}}), True, False),
        ]
        for response, transient, auth in cases:
            api = ThreadsApi("TOKEN", session=FakeSession([response]))
            with self.assertRaises(ApiError) as ctx:
                api.me()
            self.assertEqual((ctx.exception.transient, ctx.exception.auth), (transient, auth), response._body)


class InstagramCheckTest(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, size, fmt in (("a.jpg", (1080, 1350), "JPEG"), ("b.jpg", (1080, 1350), "JPEG"),
                                ("c.png", (1080, 1350), "PNG"), ("tall.jpg", (1080, 1920), "JPEG")):
            Image.new("RGB", size, "white").save(os.path.join(self.tmp.name, name), fmt)
        self.good = {"id": "ig-2026-11-12-quiz", "publish_at": "2026-11-12T15:00:00Z", "kind": "quiz",
                     "text": "Caption #английский", "images": ["a.jpg", "b.jpg"], "alt_text": ["q", "a"]}

    def check(self, **changes):
        return check_post(dict(self.good, **changes), root=self.tmp.name, platform="instagram")

    def test_good_carousel_passes(self):
        self.assertEqual(self.check(), [])

    def test_instagram_rules(self):
        cases = {
            "must be JPEG": dict(images=["a.jpg", "c.png"]),
            "4:5": dict(images=["tall.jpg"], alt_text=["x"]),
            "alt_text": dict(alt_text=["q"]),
            "kind": dict(kind="reveal"),
            "caption": dict(text="x" * 2201),
            "hashtags": dict(text=" ".join("#t%d" % i for i in range(31))),
            "Threads field": dict(topic_tag="Английский язык"),
            "ig-": dict(id="2026-11-12-quiz"),
        }
        for expected, changes in cases.items():
            problems = self.check(**changes)
            self.assertTrue(any(expected in p for p in problems), (expected, problems))


def mp4_box(kind, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), kind.encode("latin-1")) + payload


def fake_mp4(size=(1080, 1920), seconds=10, fps=30, sound=True, faststart=True, edit_list=False):
    """An MP4 with just the boxes QC reads, and no media inside."""
    def trak(handler, codec, entry, width, height, timescale, samples):
        tkhd = mp4_box("tkhd", bytes(76) + struct.pack(">II", width << 16, height << 16))
        mdhd = mp4_box("mdhd", bytes(12) + struct.pack(">II", timescale, seconds * timescale) + bytes(4))
        hdlr = mp4_box("hdlr", bytes(8) + handler.encode() + bytes(13))
        stsd = mp4_box("stsd", bytes(4) + struct.pack(">I", 1) + struct.pack(">I4s", 8 + len(entry), codec.encode())
                       + entry)
        stts = mp4_box("stts", bytes(4) + struct.pack(">III", 1, samples, seconds * timescale // samples))
        edts = mp4_box("edts", mp4_box("elst", bytes(8))) if edit_list else b""
        return mp4_box("trak", tkhd + edts + mp4_box("mdia", mdhd + hdlr + mp4_box("minf", mp4_box("stbl", stsd + stts))))

    video = trak("vide", "avc1", bytes(78), size[0], size[1], 15360, seconds * fps)
    stereo = bytes(6) + struct.pack(">H", 1) + bytes(8) + struct.pack(">HHHHI", 2, 16, 0, 0, 48000 << 16)
    audio = trak("soun", "mp4a", stereo, 0, 0, 48000, seconds * 47) if sound else b""
    moov = mp4_box("moov", mp4_box("mvhd", bytes(12) + struct.pack(">II", 1000, seconds * 1000) + bytes(80))
                   + video + audio)
    mdat = mp4_box("mdat", bytes(32))
    return mp4_box("ftyp", b"isom" + bytes(4) + b"isomavc1") + (moov + mdat if faststart else mdat + moov)


class InstagramReelCheckTest(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Image.new("RGB", (1080, 1920), "white").save(os.path.join(self.tmp.name, "cover.jpg"), "JPEG")
        Image.new("RGB", (1080, 1350), "white").save(os.path.join(self.tmp.name, "slide.jpg"), "JPEG")
        self.good = {"id": "ig-2026-11-29-calls", "publish_at": "2026-11-29T15:00:00Z", "kind": "lesson",
                     "text": "Caption #английский", "video": "reel.mp4", "cover": "cover.jpg",
                     "alt_text": ["question", "answer"]}

    def check(self, mp4=None, **changes):
        with open(os.path.join(self.tmp.name, "reel.mp4"), "wb") as fh:
            fh.write(fake_mp4() if mp4 is None else mp4)
        return check_post(dict(self.good, **changes), root=self.tmp.name, platform="instagram")

    def test_good_reel_passes(self):
        self.assertEqual(self.check(), [])

    def test_reel_rules(self):
        cases = {
            "faststart": dict(mp4=fake_mp4(faststart=False)),
            "edit lists": dict(mp4=fake_mp4(edit_list=True)),
            "muted": dict(mp4=fake_mp4(sound=False)),
            "a Reel here is 1080x1920": dict(mp4=fake_mp4(size=(720, 1280))),
            "lasts 2.0 s": dict(mp4=fake_mp4(seconds=2)),
            "20.0 fps": dict(mp4=fake_mp4(fps=20)),
            "not a readable MP4": dict(mp4=mp4_box("ftyp") + struct.pack(">I4s", 255, b"moov")),
            "cover nowhere.jpg not found": dict(cover="nowhere.jpg"),
            "1080x1920 JPEG": dict(cover="slide.jpg"),
            "not both": dict(images=["slide.jpg"]),
            "alt_text": dict(alt_text=[]),
            "made by tools/render_reel.py": dict(video="reel.mov"),
        }
        for expected, changes in cases.items():
            problems = self.check(**changes)
            self.assertTrue(any(expected in p for p in problems), (expected, problems))

    def test_a_reel_caption_never_talks_about_slides(self):
        swipe = dict(self.good, text="Что она предлагает?\n\nЛистай, ответ на втором слайде 👉")
        self.assertTrue(any("slides or swiping" in e for e in check_queue([swipe], platform="instagram")))
        watch = dict(self.good, text="Что она предлагает?\n\nОтвет в конце ролика 👀")
        self.assertFalse(any("slides or swiping" in e for e in check_queue([watch], platform="instagram")))


class QueueTest(unittest.TestCase):
    def test_committed_queue_passes_qc(self):
        self.assertEqual(check_queue(load_queue()), [])

    def test_committed_instagram_queue_passes_qc(self):
        from qc import QUEUES
        self.assertEqual(check_queue(load_queue(QUEUES["instagram"]), platform="instagram"), [])


if __name__ == "__main__":
    unittest.main()
