"""Offline tests: run with  python -m unittest discover -s tests -v

They cover everything that doesn't need a live Discord connection: duration parsing,
the database/case layer, the permission resolution and that every cog loads and
registers valid slash commands.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discord  # noqa: E402

from config import PERMISSION_KEYS, Settings  # noqa: E402
from core.cases import Action, CaseService  # noqa: E402
from core.errors import ModerationError  # noqa: E402
from core.permissions import PermissionManager  # noqa: E402
from database.manager import Database  # noqa: E402
from utils.duration import format_duration, is_permanent, parse_duration  # noqa: E402


def make_settings(tmp: Path, **overrides) -> Settings:
    base = dict(
        token="x", client_id=1, dev_guild_ids=frozenset(), owner_id=999, log_channel_id=None,
        database_path=tmp / "t.db", timezone=ZoneInfo("UTC"), log_level="INFO", sync_commands=False,
        guild_owner_bypass=True, public_replies=True, evidence_dir=tmp / 'evidence',
        tier_roles={
            "head_admin": frozenset({10}), "administrator": frozenset({20}),
            "moderator": frozenset({30}), "trial_moderator": frozenset({40}),
        },
    )
    base.update(overrides)
    return Settings(**base)


def fake_member(user_id: int, role_ids: list[int], guild_id: int = 1, owner_id: int = 5):
    m = SimpleNamespace(id=user_id, roles=[SimpleNamespace(id=r) for r in role_ids],
                        guild=SimpleNamespace(id=guild_id, owner_id=owner_id))
    return m


class DurationTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_duration("10s"), 10)
        self.assertEqual(parse_duration("5m"), 300)
        self.assertEqual(parse_duration("1d12h"), 129600)
        self.assertEqual(parse_duration("28d"), 28 * 86400)
        self.assertEqual(parse_duration("0s", allow_zero=True), 0)

    def test_invalid(self):
        for bad in ("", "abc", "10", "5x", "-5m", "1h30", "m5"):
            with self.assertRaises(ModerationError, msg=bad):
                parse_duration(bad)
        with self.assertRaises(ModerationError):
            parse_duration("0s")

    def test_stack_mute(self):
        from utils.duration import stack_mute
        cap = 28 * 86400
        now = 1_000_000
        self.assertEqual(stack_mute(now, now + 600, 300, max_seconds=cap), (900, 300))  # 10m left + 5m = 15m
        self.assertEqual(stack_mute(now, None, 300, max_seconds=cap), (300, 0))  # nothing running
        self.assertEqual(stack_mute(now, now - 5, 300, max_seconds=cap), (300, 0))  # already ended
        with self.assertRaises(ModerationError):
            stack_mute(now, now + 27 * 86400, 2 * 86400, max_seconds=cap)

    def test_helpers(self):
        self.assertTrue(is_permanent("Permanent"))
        self.assertFalse(is_permanent("1d"))
        self.assertEqual(format_duration(93784), "1 day, 2 hours, 3 minutes, 4 seconds")


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.cases = CaseService(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_sequential_ids_per_guild(self):
        a = await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="a")
        b = await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="b")
        c = await self.cases.create(guild_id=2, action=Action.WARN, moderator_id=1, target_id=2, reason="c")
        self.assertEqual((a.case_id, b.case_id, c.case_id), (1, 2, 1))

    async def test_concurrent_creation_has_no_duplicates(self):
        made = await asyncio.gather(*[
            self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason=str(i))
            for i in range(40)
        ])
        self.assertEqual(sorted(c.case_id for c in made), list(range(1, 41)))

    async def test_ids_not_reused_after_delete(self):
        a = await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="a")
        await self.cases.delete(1, a.case_id, actor_id=9)
        b = await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="b")
        self.assertEqual(b.case_id, 2)
        audit = await self.db.fetchall("SELECT action FROM case_audit WHERE guild_id = 1")
        self.assertEqual([r["action"] for r in audit], ["delete"])

    async def test_persistence_across_restart(self):
        await self.cases.create(guild_id=1, action=Action.BAN, moderator_id=1, target_id=2, reason="x", metadata={"k": 1})
        await self.db.close()
        db2 = Database(Path(self.tmp.name) / "t.db")
        await db2.connect()
        got = await CaseService(db2).get(1, 1)
        self.assertEqual((got.reason, got.metadata), ("x", {"k": 1}))
        await db2.close()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()

    async def test_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            async with self.db.transaction() as tx:
                await self.cases._create(tx, guild_id=1, action="warn", moderator_id=1, target_id=2,
                                         reason="r", expires_at=None, metadata=None)
                raise RuntimeError("boom")
        self.assertIsNone(await self.cases.get(1, 1))
        nxt = await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="r")
        self.assertEqual(nxt.case_id, 1)  # counter rolled back too

    async def test_mute_lifecycle(self):
        exp = int(time.time()) - 5
        m = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=3, reason="spam", expires_at=exp)
        self.assertIsNotNone(await self.cases.get_active_mute(1, 2))
        self.assertEqual([x.case_id for x in await self.cases.due_mutes(int(time.time()))], [m.case_id])
        # a newer mute supersedes the old one
        m2 = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=3, reason="again", expires_at=None)
        self.assertFalse((await self.cases.get(1, m.case_id)).active)
        self.assertEqual(len(await self.cases.permanent_mutes()), 1)
        # scheduler-style unmute only applies to the mute it saw
        self.assertIsNone(await self.cases.record_unmute(guild_id=1, target_id=2, moderator_id=0, reason="auto", only_if_case=m.case_id))
        u = await self.cases.record_unmute(guild_id=1, target_id=2, moderator_id=0, reason="auto", only_if_case=m2.case_id)
        self.assertEqual(u.action, "unmute")
        self.assertIsNone(await self.cases.get_active_mute(1, 2))
        self.assertFalse((await self.cases.get(1, m2.case_id)).active)

    async def test_active_mute_cannot_be_deleted(self):
        m = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=3, reason="x", expires_at=None)
        with self.assertRaises(ModerationError):
            await self.cases.delete(1, m.case_id, actor_id=9)

    async def test_warning_management(self):
        w1 = await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="one")
        await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="two")
        await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="kick")
        self.assertEqual(await self.cases.count_active_warnings(1, 2), 2)
        await self.cases.set_active(1, w1.case_id, False, actor_id=9)
        self.assertEqual(await self.cases.count_active_warnings(1, 2), 1)
        with self.assertRaises(ModerationError):
            await self.cases.set_active(1, w1.case_id, False, actor_id=9)
        cleared = await self.cases.revoke_all_warnings(1, 2, actor_id=9)
        self.assertEqual(len(cleared), 1)
        self.assertEqual(await self.cases.count_active_warnings(1, 2), 0)
        history = await self.cases.for_target(1, 2)
        self.assertEqual(len(history), 3)  # nothing is lost
        old, case = await self.cases.update_reason(1, w1.case_id, "edited", actor_id=9)
        self.assertEqual((old, case.reason), ("one", "edited"))
        with self.assertRaises(ModerationError):
            await self.cases.set_active(1, 3, True, actor_id=9)  # kick case

    async def test_unban_lifts_ban_cases(self):
        b = await self.cases.create(guild_id=1, action=Action.BAN, moderator_id=1, target_id=2, reason="x")
        await self.cases.record_unban(guild_id=1, target_id=2, moderator_id=1, reason="appeal")
        self.assertFalse((await self.cases.get(1, b.case_id)).active)

    async def test_log_channel_setting(self):
        self.assertIsNone(await self.db.get_log_channel(1))
        await self.db.set_log_channel(1, 123)
        await self.db.set_log_channel(1, 456)
        self.assertEqual(await self.db.get_log_channel(1), 456)

    async def test_permissions(self):
        pm = PermissionManager(self.db, make_settings(Path(self.tmp.name)))
        orig = discord.Member
        # has_permission needs isinstance(member, discord.Member) -> use a tiny subclass shim
        class M(discord.Member):  # type: ignore[misc]
            def __init__(self, ns): self._ns = ns
            id = property(lambda s: s._ns.id)
            roles = property(lambda s: s._ns.roles)
            guild = property(lambda s: s._ns.guild)
        owner = M(fake_member(999, []))
        server_owner = M(fake_member(5, []))
        head, admin, mod, trial, nobody = (M(fake_member(i, [r])) for i, r in ((11, 10), (21, 20), (31, 30), (41, 40), (51, 99)))
        for key in PERMISSION_KEYS:
            self.assertTrue(await pm.has_permission(owner, key))
            self.assertTrue(await pm.has_permission(server_owner, key))
            self.assertTrue(await pm.has_permission(head, key))
            self.assertFalse(await pm.has_permission(nobody, key))
        self.assertTrue(await pm.has_permission(admin, "ban"))
        self.assertFalse(await pm.has_permission(admin, "config"))
        self.assertFalse(await pm.has_permission(mod, "ban"))
        self.assertTrue(await pm.has_permission(mod, "mute"))
        self.assertTrue(await pm.has_permission(trial, "warn"))
        self.assertTrue(await pm.has_permission(trial, "purge"))
        self.assertFalse(await pm.has_permission(trial, "kick"))
        self.assertFalse(await pm.has_permission(trial, "modlogs.delete"))
        # runtime grants
        self.assertFalse(await pm.has_permission(trial, "kick"))
        self.assertTrue(await pm.grant(1, "kick", 40))
        self.assertFalse(await pm.grant(1, "kick", 40))
        self.assertTrue(await pm.has_permission(trial, "kick"))
        self.assertTrue(await pm.revoke(1, "kick", 40))
        self.assertFalse(await pm.has_permission(trial, "kick"))
        with self.assertRaises(ValueError):
            await pm.has_permission(owner, "nonsense")


class EvidenceAndSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_evidence_roundtrip_and_delete(self):
        from core.evidence import EvidenceService, PendingEvidence, to_files
        svc = EvidenceService(self.db, Path(self.tmp.name) / "evidence")
        items = [PendingEvidence("evidence-1.png", "image/png", b"abc"), PendingEvidence("evidence-2.jpg", "image/jpeg", b"defg")]
        await svc.save(1, 7, items)
        loaded = await svc.load(1, 7)
        self.assertEqual([(e.filename, e.data) for e in loaded], [("evidence-1.png", b"abc"), ("evidence-2.jpg", b"defg")])
        self.assertEqual(len(to_files(loaded)), 2)
        await svc.delete_for_case(1, 7)
        self.assertEqual(await svc.load(1, 7), [])
        self.assertEqual(list((Path(self.tmp.name) / "evidence" / "1").glob("*")), [])

    async def test_evidence_rejects_non_images(self):
        from core.evidence import EvidenceService
        bad = SimpleNamespace(content_type="application/pdf", size=10)
        with self.assertRaises(ModerationError):
            await EvidenceService.collect([bad])
        big = SimpleNamespace(content_type="image/png", size=9 * 1024 * 1024)
        with self.assertRaises(ModerationError):
            await EvidenceService.collect([big])

    async def test_guild_settings(self):
        self.assertIsNone(await self.db.get_setting(1, "log.messages"))
        await self.db.set_setting(1, "log.messages", 55)
        self.assertEqual(await self.db.get_setting(1, "log.messages"), 55)
        await self.db.set_setting(1, "log.messages", None)
        self.assertIsNone(await self.db.get_setting(1, "log.messages"))
        # survives a fresh connection (cache is not the source of truth)
        await self.db.set_setting(2, "log.members", 9)
        await self.db.close()
        db2 = Database(Path(self.tmp.name) / "t.db"); await db2.connect()
        self.assertEqual(await db2.get_setting(2, "log.members"), 9)
        await db2.close()
        self.db = Database(Path(self.tmp.name) / "t.db"); await self.db.connect()

    def test_embeds_with_avatars_and_evidence(self):
        from core.cases import Case
        from utils import embeds
        user = SimpleNamespace(id=42, name="akash", display_name="Akash", display_avatar=SimpleNamespace(url="https://cdn/x.png"))
        mod = SimpleNamespace(id=7, name="riya", display_name="Riya", display_avatar=SimpleNamespace(url="https://cdn/y.png"))
        case = Case(1, 3, 42, 7, "warn", "spam", int(time.time()), None, True, {})
        e = embeds.case_embed(case, target=user, moderator=mod, evidence_url="attachment://evidence-1.png", evidence_count=2)
        self.assertEqual(e.thumbnail.url, "https://cdn/x.png")
        self.assertEqual(e.author.name, "Riya")
        self.assertEqual(e.image.url, "attachment://evidence-1.png")
        r = embeds.action_result_embed(case, target=user, moderator=mod, dm_sent=True, logged=True)
        self.assertIn("Case #3", r.title)
        self.assertTrue(any(f.name == "Member" for f in r.fields))


class CogLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_extensions_load_and_register_commands(self):
        from bot import EXTENSIONS, ModBot

        with tempfile.TemporaryDirectory() as tmp:
            bot = ModBot(make_settings(Path(tmp)))
            for ext in EXTENSIONS:
                await bot.load_extension(ext)
            names = {c.qualified_name for c in bot.tree.walk_commands()}
            expected = {"ban", "kick", "unban", "mute", "unmute", "softban", "purge", "slowmode", "warn",
                        "warnings", "modlogs", "case", "config logchannel", "config grant", "config revoke",
                        "config permissions", "config view", "logs messages", "logs members", "logs status",
                        "channel appeals"}
            self.assertEqual(expected - names, set())
            # every command must be guild-only and guarded by a permission check
            for cmd in bot.tree.walk_commands():
                if isinstance(cmd, discord.app_commands.Command):
                    self.assertTrue(cmd.checks, f"/{cmd.qualified_name} has no permission check")
            await bot.close()


class AppealTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from core.appeals import AppealService
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.cases = CaseService(self.db)
        self.appeals = AppealService(self.db, cooldown_seconds=14 * 86400)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def _make(self, user_id=2, kind="ban", case_id=1):
        return await self.appeals.create(
            guild_id=1, user_id=user_id, case_id=case_id, kind=kind, answers={"story": "a", "why": "b", "extra": ""}
        )

    async def test_create_and_roundtrip(self):
        a = await self._make()
        got = await self.appeals.get(a.id)
        self.assertEqual((got.status, got.kind, got.answers["why"]), ("pending", "ban", "b"))
        await self.appeals.set_message(a.id, 10, 20)
        got = await self.appeals.get(a.id)
        self.assertEqual((got.channel_id, got.message_id), (10, 20))

    async def test_only_one_pending_appeal(self):
        await self._make()
        with self.assertRaises(ModerationError):
            await self._make()
        await self._make(user_id=3)  # other members are unaffected
        await self._make_other_guild()

    async def _make_other_guild(self):
        await self.appeals.create(guild_id=2, user_id=2, case_id=1, kind="ban", answers={})

    async def test_concurrent_submissions_create_one_appeal(self):
        results = await asyncio.gather(*[self._make() for _ in range(5)], return_exceptions=True)
        self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1)

    async def test_denied_appeal_starts_14_day_cooldown(self):
        a = await self._make()
        denied = await self.appeals.decide(a.id, "denied", decided_by=9, note="no")
        self.assertEqual(self.appeals.retry_at(denied), denied.decided_at + 14 * 86400)
        with self.assertRaises(ModerationError) as ctx:
            await self._make()
        self.assertIn("appeal again", ctx.exception.message)
        with self.assertRaises(ModerationError):
            await self.appeals.check(1, 2)
        # 13 days later: still blocked; 15 days later: allowed
        await self.db.execute("UPDATE appeals SET decided_at = ? WHERE id = ?", (int(time.time()) - 13 * 86400, a.id))
        with self.assertRaises(ModerationError):
            await self.appeals.check(1, 2)
        await self.db.execute("UPDATE appeals SET decided_at = ? WHERE id = ?", (int(time.time()) - 15 * 86400, a.id))
        await self.appeals.check(1, 2)
        await self._make()

    async def test_accepted_appeal_has_no_cooldown(self):
        a = await self._make()
        accepted = await self.appeals.decide(a.id, "accepted", decided_by=9, note=None)
        self.assertIsNone(self.appeals.retry_at(accepted))
        await self.appeals.check(1, 2)
        await self._make(case_id=5)

    async def test_decide_only_once(self):
        a = await self._make()
        await self.appeals.decide(a.id, "accepted", decided_by=9, note=None)
        with self.assertRaises(ModerationError):
            await self.appeals.decide(a.id, "denied", decided_by=8, note=None)
        with self.assertRaises(ModerationError):
            await self.appeals.decide(999, "denied", decided_by=8, note=None)
        self.assertEqual((await self.appeals.get(a.id)).decided_by, 9)

    async def test_cancel_removes_only_pending(self):
        a = await self._make()
        await self.appeals.cancel(a.id)
        self.assertIsNone(await self.appeals.get(a.id))
        await self._make()  # can try again
        b = await self.appeals.pending(1, 2)
        await self.appeals.decide(b.id, "denied", decided_by=9, note=None)
        await self.appeals.cancel(b.id)  # decided appeals are history, never deleted
        self.assertIsNotNone(await self.appeals.get(b.id))

    async def test_find_punishment(self):
        from core.appeal_ui import find_punishment
        bot = SimpleNamespace(cases=self.cases)
        banned = {"yes": True}

        async def fetch_ban(obj):
            if not banned["yes"]:
                raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Ban")
            return SimpleNamespace()

        guild = SimpleNamespace(id=1, fetch_ban=fetch_ban)
        with self.assertRaises(ModerationError):  # no record at all
            await find_punishment(bot, guild, 2, "ban")
        ban = await self.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="x")
        self.assertEqual((await find_punishment(bot, guild, 2, "ban")).case_id, ban.case_id)
        banned["yes"] = False  # unbanned outside the bot
        with self.assertRaises(ModerationError):
            await find_punishment(bot, guild, 2, "ban")

        with self.assertRaises(ModerationError):
            await find_punishment(bot, guild, 2, "mute")
        mute = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=7, reason="m", expires_at=int(time.time()) + 600)
        self.assertEqual((await find_punishment(bot, guild, 2, "mute")).case_id, mute.case_id)
        await self.cases.record_mute(guild_id=1, target_id=3, moderator_id=7, reason="old", expires_at=int(time.time()) - 5)
        with self.assertRaises(ModerationError):  # expired
            await find_punishment(bot, guild, 3, "mute")

    def test_button_custom_ids_round_trip(self):
        from core.appeal_ui import AppealReviewButton, AppealStartButton
        start = AppealStartButton(123456789012345678, "mute")
        m = AppealStartButton.__discord_ui_compiled_template__.fullmatch(start.item.custom_id)
        self.assertEqual((m["guild"], m["kind"]), ("123456789012345678", "mute"))
        for action in ("accept", "deny", "log"):
            btn = AppealReviewButton(action, 42)
            m = AppealReviewButton.__discord_ui_compiled_template__.fullmatch(btn.item.custom_id)
            self.assertEqual((m["action"], m["id"]), (action, "42"))
            self.assertLessEqual(len(btn.item.custom_id), 100)
        self.assertIsNone(AppealStartButton.__discord_ui_compiled_template__.fullmatch("appeal:start:1:kick"))

    def test_review_view_disables_decision_buttons_after_decision(self):
        from core.appeal_ui import review_view
        pending = {b.item.custom_id.split(":")[2]: b.item.disabled for b in review_view(1).children}
        decided = {b.item.custom_id.split(":")[2]: b.item.disabled for b in review_view(1, decided=True).children}
        self.assertEqual(pending, {"accept": False, "deny": False, "log": False})
        self.assertEqual(decided, {"accept": True, "deny": True, "log": False})

    def test_embeds(self):
        from core.appeals import Appeal
        from core.cases import Case
        from utils import embeds
        user = SimpleNamespace(id=2, name="u", display_name="U", display_avatar=SimpleNamespace(url="https://cdn/u.png"))
        case = Case(1, 8, 2, 7, "mute", "spam " * 100, int(time.time()), int(time.time()) + 3600, True, {})
        long = "x" * 1000
        appeal = Appeal(5, 1, 2, 8, "mute", {"story": long, "why": long, "extra": "y" * 500}, "pending", None, None, int(time.time()))
        e = embeds.appeal_embed(appeal, case, user=user)
        self.assertIn("Appeal #5", e.title)
        self.assertLess(len(e), 6000)
        self.assertEqual(e.thumbnail.url, "https://cdn/u.png")
        self.assertTrue(any(f.name == "Duration" for f in e.fields))
        appeal.status, appeal.decided_by, appeal.decided_at, appeal.decision_note = "denied", 9, int(time.time()), "not yet"
        e = embeds.appeal_embed(appeal, None, user=None)  # punishment case deleted, user unknown
        self.assertTrue(any(f.name == "Staff note" for f in e.fields))
        self.assertLess(len(e), 6000)
        guild = SimpleNamespace(name="G", icon=None)
        dm = embeds.appeal_result_dm(guild, appeal, accepted=False, note="not yet", retry_at=int(time.time()) + 100)
        self.assertTrue(any(f.name == "Appeal again" for f in dm.fields))
        dm = embeds.appeal_result_dm(guild, appeal, accepted=True, note=None, retry_at=None)
        self.assertIn("accepted", dm.title)

    def test_dm_footer_points_to_button(self):
        from utils import embeds
        guild = SimpleNamespace(name="G", icon=None)
        with_btn = embeds.dm_embed(guild, "ban", "r", appealable=True)
        without = embeds.dm_embed(guild, "ban", "r")
        self.assertIn("Appeal button", with_btn.footer.text)
        self.assertNotIn("Appeal button", without.footer.text or "")

    async def test_appeals_permission_tiers(self):
        pm = PermissionManager(self.db, make_settings(Path(self.tmp.name)))

        class M(discord.Member):  # type: ignore[misc]
            def __init__(self, ns): self._ns = ns
            id = property(lambda s: s._ns.id)
            roles = property(lambda s: s._ns.roles)
            guild = property(lambda s: s._ns.guild)
        admin, mod, trial = (M(fake_member(i, [r])) for i, r in ((21, 20), (31, 30), (41, 40)))
        self.assertTrue(await pm.has_permission(admin, "appeals"))
        self.assertTrue(await pm.has_permission(mod, "appeals"))
        self.assertFalse(await pm.has_permission(trial, "appeals"))
        # moderators may answer mute appeals but not accept ban appeals (no "unban")
        self.assertTrue(await pm.has_permission(mod, "unmute"))
        self.assertFalse(await pm.has_permission(mod, "unban"))

    async def test_dynamic_items_registered_on_load(self):
        from bot import ModBot
        with tempfile.TemporaryDirectory() as tmp:
            bot = ModBot(make_settings(Path(tmp)))
            await bot.load_extension("cogs.appeals")
            self.assertEqual(len(bot._connection._view_store._dynamic_items), 2)
            await bot.close()


class AppealDecisionFlowTests(unittest.IsolatedAsyncioTestCase):
    """execute_decision against fake Discord objects and a real database."""

    async def asyncSetUp(self):
        from unittest.mock import AsyncMock, MagicMock
        from bot import ModBot
        self.AsyncMock, self.MagicMock = AsyncMock, MagicMock
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = ModBot(make_settings(Path(self.tmp.name)))  # owner_id=999 passes every permission check
        await self.bot.db.connect()

        self.edited = []
        partial = SimpleNamespace(edit=AsyncMock(side_effect=lambda **kw: self.edited.append(kw)))
        self.channel = SimpleNamespace(id=50, get_partial_message=lambda mid: partial)
        self.unbanned, self.timeouts = [], []
        banned = {"yes": True}
        self.banned = banned

        async def fetch_ban(obj):
            if not banned["yes"]:
                raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Ban")
            return SimpleNamespace(user=SimpleNamespace(id=obj.id))

        async def unban(user, reason=None):
            self.unbanned.append(user.id)
            banned["yes"] = False

        async def timeout(until, reason=None):
            self.timeouts.append(until)

        self.member = SimpleNamespace(id=2, is_timed_out=lambda: True, timeout=timeout)
        perms = SimpleNamespace(ban_members=True, moderate_members=True)
        self.guild = SimpleNamespace(
            id=1, name="G", icon=None, me=SimpleNamespace(id=1000, guild_permissions=perms),
            fetch_ban=fetch_ban, unban=unban, get_member=lambda uid: self.member,
            get_channel_or_thread=lambda cid: self.channel,
        )
        self.reviewer = SimpleNamespace(id=999, name="rev", display_name="Rev", roles=[], guild=self.guild)
        self.interaction = SimpleNamespace(guild=self.guild, user=self.reviewer, extras={})
        self.dms = []
        self.user = SimpleNamespace(id=2, name="u", display_name="U", bot=False,
                                    display_avatar=SimpleNamespace(url="https://cdn/u.png"),
                                    send=AsyncMock(side_effect=lambda **kw: self.dms.append(kw) or SimpleNamespace()))
        self.bot.get_user = lambda uid: self.user if uid == 2 else None

    async def asyncTearDown(self):
        await self.bot.close()
        self.tmp.cleanup()

    async def _appeal(self, kind, case):
        a = await self.bot.appeals.create(guild_id=1, user_id=2, case_id=case.case_id, kind=kind, answers={"story": "s", "why": "w"})
        await self.bot.appeals.set_message(a.id, 50, 60)
        return a

    async def test_accept_ban_unbans_and_records(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        embed = await execute_decision(self.bot, self.interaction, self.guild, a.id, True, " welcome back ")
        self.assertEqual(self.unbanned, [2])
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")
        self.assertFalse((await self.bot.cases.get(1, ban.case_id)).active)  # ban case lifted
        history = [c.action for c in await self.bot.cases.for_target(1, 2)]
        self.assertEqual(history, ["unban", "ban"])
        self.assertEqual(len(self.dms), 1)
        self.assertIn("accepted", self.dms[0]["embed"].title)
        self.assertEqual(self.edited[0]["view"].children[0].item.disabled, True)  # Accept greyed out
        self.assertIn("lifted", embed.description)
        with self.assertRaises(ModerationError):  # second click
            await execute_decision(self.bot, self.interaction, self.guild, a.id, False, "")

    async def test_accept_mute_removes_timeout(self):
        from core.appeal_ui import execute_decision
        mute = await self.bot.cases.record_mute(guild_id=1, target_id=2, moderator_id=7, reason="m", expires_at=None)
        a = await self._appeal("mute", mute)
        await execute_decision(self.bot, self.interaction, self.guild, a.id, True, "")
        self.assertEqual(self.timeouts, [None])
        self.assertIsNone(await self.bot.cases.get_active_mute(1, 2))
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")

    async def test_deny_starts_cooldown_and_keeps_punishment(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        embed = await execute_decision(self.bot, self.interaction, self.guild, a.id, False, "not yet")
        self.assertEqual(self.unbanned, [])
        self.assertTrue((await self.bot.cases.get(1, ban.case_id)).active)
        dm = self.dms[0]["embed"]
        self.assertIn("denied", dm.title)
        self.assertTrue(any(f.name == "Appeal again" for f in dm.fields))
        self.assertIn("14 days", embed.description)
        with self.assertRaises(ModerationError):
            await self.bot.appeals.check(1, 2)

    async def test_accept_when_already_unbanned(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        self.banned["yes"] = False  # a moderator used /unban in the meantime
        embed = await execute_decision(self.bot, self.interaction, self.guild, a.id, True, "")
        self.assertEqual(self.unbanned, [])
        self.assertIn("already", embed.description)
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")

    async def test_decision_needs_permissions(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)

        class M(discord.Member):  # type: ignore[misc]
            def __init__(self): pass
            id = property(lambda s: 31)
            roles = property(lambda s: [SimpleNamespace(id=30)])  # moderator tier
            guild = property(lambda s: SimpleNamespace(id=1, owner_id=5))
        mod_interaction = SimpleNamespace(guild=self.guild, user=M(), extras={})
        with self.assertRaises(ModerationError):  # moderators can't unban, so can't accept a ban appeal
            await execute_decision(self.bot, mod_interaction, self.guild, a.id, True, "")
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "pending")
        await execute_decision(self.bot, mod_interaction, self.guild, a.id, False, "")  # but may deny it
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "denied")


if __name__ == "__main__":
    unittest.main()
