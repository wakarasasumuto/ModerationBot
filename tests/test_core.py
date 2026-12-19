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
                        "config permissions", "config view", "logs messages", "logs members", "logs status"}
            self.assertEqual(expected - names, set())
            # every command must be guild-only and guarded by a permission check
            for cmd in bot.tree.walk_commands():
                if isinstance(cmd, discord.app_commands.Command):
                    self.assertTrue(cmd.checks, f"/{cmd.qualified_name} has no permission check")
            await bot.close()


if __name__ == "__main__":
    unittest.main()
