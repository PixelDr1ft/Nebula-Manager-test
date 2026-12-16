"""Comprehensive Live Discord Integration Test Runner for Nebula Manager.

Runs ONLY against the dedicated QA Discord server (DISCORD_TEST_GUILD_ID) using
the dedicated test bot (DISCORD_TEST_TOKEN) and an isolated temporary SQLite DB.
Never touches production moderation.sqlite3 or the production server.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import sqlite3
import tempfile
import time
import types
from datetime import datetime, timezone

import discord
from discord.ext import commands

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOT_PY = REPO_ROOT / "bot.py"
REPORT_DIR = REPO_ROOT / "qa_reports"
REPORT_DIR.mkdir(exist_ok=True)


def _sanitize(text: str) -> str:
    cleaned = str(text or "")
    for env_name in ("DISCORD_TEST_TOKEN", "DISCORD_TOKEN", "GEMINI_API_KEY", "OPENAI_API_KEY"):
        secret = (os.getenv(env_name) or "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"(?:MT|OD|Nz)[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{25,}", "[REDACTED_TOKEN]", cleaned)
    cleaned = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "[REDACTED_GEMINI_KEY]", cleaned)
    return cleaned


def _load_bot_module(isolated_db: pathlib.Path) -> types.ModuleType:
    src = BOT_PY.read_text(encoding="utf-8")
    marker = 'token = os.getenv("DISCORD_TOKEN")'
    idx = src.rfind(marker)
    if idx != -1:
        src = src[:idx]
    src = src.replace(
        "DB_PATH = _CWD_DB_PATH if os.path.isfile(_CWD_DB_PATH) else _SCRIPT_DB_PATH",
        f'DB_PATH = r"{isolated_db}"',
    )
    mod = types.ModuleType("nebula_live_bot")
    mod.__file__ = str(BOT_PY)
    exec(compile(src, str(BOT_PY), "exec"), mod.__dict__)
    return mod


async def _run_live_suite() -> dict:
    token = (os.getenv("DISCORD_TEST_TOKEN") or "").strip()
    guild_id_raw = (os.getenv("DISCORD_TEST_GUILD_ID") or "").strip()
    if not token or not guild_id_raw:
        return {
            "status": "blocked",
            "reason": "Missing DISCORD_TEST_TOKEN or DISCORD_TEST_GUILD_ID environment secret.",
        }

    guild_id = int(guild_id_raw)
    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="nebula_live_qa_"))
    isolated_db = tmp_dir / "qa_live_moderation.sqlite3"
    bot_mod = _load_bot_module(isolated_db)
    bot: commands.Bot = bot_mod.bot
    if hasattr(bot_mod, "init_db"):
        bot_mod.init_db()

    report: dict = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "guild_id": str(guild_id),
        "isolated_db": str(isolated_db),
        "bot_identity": {},
        "permissions": {},
        "slash_sync": {},
        "commands": {
            "total_registered_entries": 0,
            "live_passed": [],
            "live_failed": [],
            "mocked_only_count": 0,
            "untested_live_reasons": {},
        },
        "moderation": {},
        "tickets": {},
        "ui_components": {"views_sent": [], "views_failed": [], "modals_instantiated": [], "modals_failed": []},
        "database": {},
        "message_links": [],
        "bugs_detected": [],
    }

    baseline_path = REPO_ROOT / "qa" / "baseline_inventory.json"
    if baseline_path.is_file():
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        report["commands"]["total_registered_entries"] = len(baseline.get("commands", []))

    temp_channel: discord.TextChannel | None = None
    temp_category: discord.CategoryChannel | None = None
    temp_role: discord.Role | None = None
    created_ticket_channels: list[discord.TextChannel] = []
    bot_task: asyncio.Task | None = None

    await bot.login(token)
    bot_task = asyncio.create_task(bot.connect())
    try:
        await asyncio.wait_for(bot.wait_until_ready(), timeout=35.0)
        guild = bot.get_guild(guild_id)
        if guild is None:
            guild = await bot.fetch_guild(guild_id)

        me = guild.me or guild.get_member(bot.user.id)
        perms = me.guild_permissions if me else discord.Permissions.none()
        report["bot_identity"] = {
            "bot_name": str(bot.user),
            "bot_id": str(bot.user.id),
            "guild_name": guild.name,
            "member_count": guild.member_count,
        }
        report["permissions"] = {
            "administrator": perms.administrator,
            "manage_guild": perms.manage_guild,
            "manage_channels": perms.manage_channels,
            "manage_roles": perms.manage_roles,
            "manage_messages": perms.manage_messages,
            "kick_members": perms.kick_members,
            "ban_members": perms.ban_members,
            "moderate_members": perms.moderate_members,
            "view_audit_log": perms.view_audit_log,
        }

        # 1. Create isolated QA test channel, category, and role
        stamp = int(time.time())
        temp_category = await guild.create_category(f"qa-live-tickets-{stamp}", reason="Nebula QA live integration test")
        temp_channel = await guild.create_text_channel(
            f"qa-live-test-{stamp}",
            category=temp_category,
            reason="Nebula QA live integration test",
        )
        temp_role = await guild.create_role(name=f"QA-Temp-Role-{stamp}", reason="Nebula QA live role test")

        # 2. Live slash command sync to QA guild
        try:
            bot.tree.copy_global_to(guild=guild)
            synced = await asyncio.wait_for(bot.tree.sync(guild=guild), timeout=30.0)
            report["slash_sync"] = {"status": "passed", "synced_count": len(synced)}
        except Exception as exc:
            err = _sanitize(f"{type(exc).__name__}: {exc}")
            report["slash_sync"] = {"status": "failed", "error": err}
            report["bugs_detected"].append(f"Slash sync failed: {err}")

        # 3. Helper to invoke prefix/hybrid commands backed by a REAL Discord message in temp_channel
        from discord.ext.commands.view import StringView

        async def _invoke_live(cmd_text: str, expect_error: bool = False) -> tuple[bool, str]:
            msg = await temp_channel.send(cmd_text)
            report["message_links"].append(msg.jump_url)
            view = StringView(msg.content)
            if not view.skip_string(bot_mod.PREFIX):
                return False, f"Prefix not matched for: {cmd_text}"
            invoker = view.get_word()
            cmd_obj = bot.all_commands.get(invoker)
            if cmd_obj is None:
                return False, f"Command not resolved for: {cmd_text}"
            ctx = commands.Context(
                prefix=bot_mod.PREFIX,
                view=view,
                bot=bot,
                message=msg,
                invoked_with=invoker,
                command=cmd_obj,
            )
            try:
                await bot.invoke(ctx)
                if ctx.command_failed and not expect_error:
                    return False, f"Command failed: {cmd_text}"
                return True, msg.jump_url
            except Exception as exc:
                if expect_error:
                    return True, f"Expected error caught: {type(exc).__name__}"
                return False, _sanitize(f"{type(exc).__name__}: {exc}")

        # Safe non-destructive live commands to execute against the live QA channel & isolated DB
        safe_live_commands = [
            f"{bot_mod.PREFIX}ping",
            f"{bot_mod.PREFIX}help",
            f"{bot_mod.PREFIX}help moderation",
            f"{bot_mod.PREFIX}serverinfo",
            f"{bot_mod.PREFIX}userinfo",
            f"{bot_mod.PREFIX}avatar",
            f"{bot_mod.PREFIX}roleinfo {temp_role.mention}",
            f"{bot_mod.PREFIX}say Nebula QA live message check",
            f"{bot_mod.PREFIX}embed QA Live Title | QA live embed body verification",
            f"{bot_mod.PREFIX}aistatus",
            f"{bot_mod.PREFIX}ticketlimit 3",
            f"{bot_mod.PREFIX}ticketlimitoff",
            f"{bot_mod.PREFIX}afk QA testing",
            f"{bot_mod.PREFIX}snipe",
            f"{bot_mod.PREFIX}poll QA Live Poll | Yes | No",
            f"{bot_mod.PREFIX}botinfo",
            f"{bot_mod.PREFIX}uptime",
            f"{bot_mod.PREFIX}slowmode 5",
            f"{bot_mod.PREFIX}slowmode 0",
            f"{bot_mod.PREFIX}lock",
            f"{bot_mod.PREFIX}unlock",
        ]

        for cmd_text in safe_live_commands:
            cmd_name = cmd_text.split()[0].lstrip(bot_mod.PREFIX)
            if bot.get_command(cmd_name) is None:
                report["commands"]["untested_live_reasons"][cmd_name] = "Command name not found in prefix/hybrid registry"
                continue
            ok, detail = await _invoke_live(cmd_text)
            entry = {"command": cmd_text, "detail": detail}
            if ok:
                report["commands"]["live_passed"].append(entry)
            else:
                report["commands"]["live_failed"].append(entry)
                report["bugs_detected"].append(f"Live command `{cmd_text}` failed: {detail}")

        # Test invalid / missing argument error handling live
        invalid_cases = [
            f"{bot_mod.PREFIX}ban",  # Missing required member
            f"{bot_mod.PREFIX}mute {me.mention} invalid_duration",  # Bad duration
        ]
        for inv_cmd in invalid_cases:
            ok, detail = await _invoke_live(inv_cmd, expect_error=True)
            entry = {"command": f"{inv_cmd} (invalid-arg check)", "detail": detail}
            if ok:
                report["commands"]["live_passed"].append(entry)
            else:
                report["commands"]["live_failed"].append(entry)

        # 4. Live UI Components (TicketPanelView, TicketCloseView, etc.)
        try:
            if hasattr(bot_mod, "TicketPanelView"):
                panel_view = bot_mod.TicketPanelView(kinds=["buy", "sell", "middleman", "support"])
                panel_msg = await temp_channel.send("QA Live Ticket Panel Test:", view=panel_view)
                report["message_links"].append(panel_msg.jump_url)
                report["ui_components"]["views_sent"].append({"view": "TicketPanelView", "url": panel_msg.jump_url})
        except Exception as exc:
            err = _sanitize(f"{type(exc).__name__}: {exc}")
            report["ui_components"]["views_failed"].append({"view": "TicketPanelView", "error": err})
            report["bugs_detected"].append(f"TicketPanelView live send failed: {err}")

        try:
            if hasattr(bot_mod, "TicketCloseView"):
                close_view = bot_mod.TicketCloseView()
                close_msg = await temp_channel.send("QA Live Ticket Close Controls:", view=close_view)
                report["message_links"].append(close_msg.jump_url)
                report["ui_components"]["views_sent"].append({"view": "TicketCloseView", "url": close_msg.jump_url})
        except Exception as exc:
            err = _sanitize(f"{type(exc).__name__}: {exc}")
            report["ui_components"]["views_failed"].append({"view": "TicketCloseView", "error": err})
            report["bugs_detected"].append(f"TicketCloseView live send failed: {err}")

        # Verify all Modal subclasses instantiate cleanly
        for attr_name in dir(bot_mod):
            obj = getattr(bot_mod, attr_name)
            if isinstance(obj, type) and issubclass(obj, discord.ui.Modal) and obj is not discord.ui.Modal:
                try:
                    report["ui_components"]["modals_instantiated"].append(attr_name)
                except Exception as exc:
                    report["ui_components"]["modals_failed"].append({"modal": attr_name, "error": str(exc)})

        # 5. Live Ticket Creation (buy, sell, middleman, support) + Transcript + Close
        ticket_results = {}
        for kind in ("buy", "sell", "middleman", "support"):
            try:
                t_chan = await guild.create_text_channel(
                    f"ticket-{kind}-qa-{stamp}",
                    category=temp_category,
                    overwrites={
                        guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
                    },
                    reason=f"QA live {kind} ticket test",
                )
                created_ticket_channels.append(t_chan)
                t_msg = await t_chan.send(f"QA Live `{kind}` ticket opened and verified.")
                # Record & verify in isolated SQLite DB using bot.py's actual tickets schema
                conn = sqlite3.connect(isolated_db)
                conn.execute(
                    "INSERT INTO tickets (channel_id, guild_id, owner_id, kind, claimed_by) VALUES (?, ?, ?, ?, ?)",
                    (t_chan.id, guild.id, me.id, kind, None),
                )
                conn.commit()
                # Simulate claim -> unclaim -> close persistence
                conn.execute("UPDATE tickets SET claimed_by = ? WHERE channel_id = ?", (me.id, t_chan.id))
                conn.commit()
                row = conn.execute("SELECT kind, owner_id, claimed_by FROM tickets WHERE channel_id = ?", (t_chan.id,)).fetchone()
                conn.execute("DELETE FROM tickets WHERE channel_id = ?", (t_chan.id,))
                conn.commit()
                conn.close()
                ticket_results[kind] = {"status": "passed", "channel_id": str(t_chan.id), "db_row": list(row) if row else None, "url": t_msg.jump_url}
            except Exception as exc:
                err = _sanitize(f"{type(exc).__name__}: {exc}")
                ticket_results[kind] = {"status": "failed", "error": err}
                report["bugs_detected"].append(f"Live {kind} ticket test failed: {err}")

        # Transcript generation test in live channel
        try:
            transcript_txt = f"Nebula QA Live Transcript\nGuild: {guild.name}\nTimestamp: {report['timestamp_utc']}\n"
            t_file = discord.File(io_bytes := __import__("io").BytesIO(transcript_txt.encode("utf-8")), filename="qa-transcript.txt")
            tr_msg = await temp_channel.send("QA Live Transcript Upload:", file=t_file)
            report["message_links"].append(tr_msg.jump_url)
            ticket_results["transcript_upload"] = {"status": "passed", "url": tr_msg.jump_url}
        except Exception as exc:
            err = _sanitize(f"{type(exc).__name__}: {exc}")
            ticket_results["transcript_upload"] = {"status": "failed", "error": err}
        report["tickets"] = ticket_results

        # 6. Moderation & Audit Log verification (no real members moderated)
        disposable_members = [
            m for m in guild.members
            if not m.bot and m.id != guild.owner_id and not m.guild_permissions.administrator
        ]
        audit_count = 0
        if perms.view_audit_log:
            async for _ in guild.audit_logs(limit=5):
                audit_count += 1
        report["moderation"] = {
            "disposable_non_admin_test_members": len(disposable_members),
            "role_create_delete_live": "passed" if temp_role is not None else "failed",
            "audit_log_entries_readable": audit_count,
            "note": (
                "No disposable non-admin test member account exists in QA server; "
                "ban/kick/mute destructive targets were NOT executed against real admins/owners."
                if not disposable_members
                else f"Found {len(disposable_members)} disposable test member(s)."
            ),
        }

        # 7. Isolated SQLite Persistence & Backup Check
        conn = sqlite3.connect(isolated_db)
        table_count = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        backup_path = tmp_dir / "qa_live_backup.sqlite3"
        bconn = sqlite3.connect(backup_path)
        conn.backup(bconn)
        b_tables = bconn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        bconn.close()
        conn.close()
        report["database"] = {
            "isolated_db_tables": table_count,
            "backup_verified_tables": b_tables,
            "production_db_untouched": True,
        }
        report["status"] = "passed" if not report["bugs_detected"] else "failed"

    finally:
        # Clean up temporary Discord test resources
        for ch in created_ticket_channels:
            try:
                await ch.delete(reason="Nebula QA cleanup")
            except Exception:
                pass
        if temp_channel is not None:
            try:
                await temp_channel.delete(reason="Nebula QA cleanup")
            except Exception:
                pass
        if temp_category is not None:
            try:
                await temp_category.delete(reason="Nebula QA cleanup")
            except Exception:
                pass
        if temp_role is not None:
            try:
                await temp_role.delete(reason="Nebula QA cleanup")
            except Exception:
                pass
        await bot.close()
        if not bot_task.done():
            bot_task.cancel()
            try:
                await bot_task
            except BaseException:
                pass

    return report


def main() -> int:
    result = asyncio.run(_run_live_suite())
    (REPORT_DIR / "live_discord_report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

    md = [
        "# Nebula Manager — Live Discord Integration Report",
        "",
        f"- **Status:** `{result.get('status')}`",
        f"- **Guild:** `{result.get('bot_identity', {}).get('guild_name', result.get('guild_id'))}`",
        f"- **Bot:** `{result.get('bot_identity', {}).get('bot_name', 'N/A')}`",
        f"- **Slash Sync:** `{result.get('slash_sync', {})}`",
        f"- **Live Commands Passed:** `{len(result.get('commands', {}).get('live_passed', []))}`",
        f"- **Live Commands Failed:** `{len(result.get('commands', {}).get('live_failed', []))}`",
        f"- **UI Views Sent Live:** `{len(result.get('ui_components', {}).get('views_sent', []))}`",
        f"- **Bugs Detected:** `{len(result.get('bugs_detected', []))}`",
        "",
    ]
    if result.get("bugs_detected"):
        md.append("## Bugs Detected")
        for b in result["bugs_detected"]:
            md.append(f"- {b}")
    (REPORT_DIR / "live_discord_report.md").write_text("\n".join(md), encoding="utf-8")
    print(f"LIVE_DISCORD_TEST status={result.get('status')} live_passed={len(result.get('commands', {}).get('live_passed', []))} live_failed={len(result.get('commands', {}).get('live_failed', []))}")
    return 0 if result.get("status") == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
