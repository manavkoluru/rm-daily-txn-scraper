"""Offline checks for Satish-to-Manav delivery; no external calls."""

import ast
import json
import os
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch


BASE = Path(__file__).parent
SATISH = "rm_daily_txns_satish_bot"


def read_tree(filename):
    return ast.parse((BASE / filename).read_text())


def execute(statements, namespace):
    tree = ast.fix_missing_locations(ast.Module(body=statements, type_ignores=[]))
    exec(compile(tree, "<routing test>", "exec"), namespace)


class SatishRoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((BASE / "bot_config.json").read_text())

    def test_account_belongs_only_to_satish(self):
        mapping = json.loads((BASE / "user_bot_mapping.json").read_text())
        owners = [bot for bot, ids in mapping.items() if "R635536" in ids]
        self.assertEqual(owners, [SATISH])
        self.assertEqual(self.config[SATISH]["token_env"], "TELEGRAM_BOT_TOKEN_SATISH")
        self.assertEqual(self.config[SATISH]["chat_id_env"], "TELEGRAM_CHAT_ID_SATISH")

    def test_group_reports_are_sent_to_satish_and_manav(self):
        for filename, variable, config_variable in (
            ("main.py", "bot_name", "bot_config"),
            ("withdraw.py", "group_bot", "bot_cfg"),
            ("withdraw_sunday.py", "group_bot", "bot_cfg"),
            ("flushout_check.py", "group_bot", "bot_cfg"),
            ("withdraw_history.py", "bot_name", "bot_cfg"),
        ):
            tree = read_tree(filename)
            main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
            candidates = [
                n for n in ast.walk(main)
                if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                and isinstance(n.value.func, ast.Name) and n.value.func.id == "send_to_bot"
                and isinstance(n.value.args[0], ast.Name) and n.value.args[0].id == variable
            ]
            send = candidates[-1]
            siblings = next(
                children for n in ast.walk(main) for _, children in ast.iter_fields(n)
                if isinstance(children, list) and send in children
            )
            statements = siblings[siblings.index(send):]
            for bot, expected in ((SATISH, [SATISH, "rm_daily_txns_manav_bot"]), ("rm_daily_txns_pavana_bot", None)):
                with self.subTest(script=filename, bot=bot):
                    sender = Mock()
                    namespace = {
                        variable: bot, config_variable: self.config,
                        "send_to_bot": sender, "message": "report",
                        "group_msg": "report", "telegram_msg": "report",
                    }
                    loop = ast.For(
                        target=ast.Name(id="_", ctx=ast.Store()),
                        iter=ast.List(elts=[ast.Constant(value=0)], ctx=ast.Load()),
                        body=statements, orelse=[],
                    )
                    execute([loop], namespace)
                    destinations = [call.args[0] for call in sender.call_args_list]
                    if expected is not None:
                        self.assertEqual(destinations, expected)
                    else:
                        self.assertIn("rm_daily_txns_others_bot", destinations)

    def test_missing_credentials_do_not_fall_back(self):
        for filename in ("main.py", "withdraw.py", "withdraw_sunday.py", "flushout_check.py", "rich_status_check.py", "withdraw_history.py"):
            with self.subTest(script=filename), patch.dict(os.environ, {}, clear=True):
                function = next(n for n in read_tree(filename).body if isinstance(n, ast.FunctionDef) and n.name == "send_to_bot")
                namespace = {"os": os, "requests": Mock(), "print": Mock()}
                execute([function], namespace)
                namespace["send_to_bot"](SATISH, self.config, "private report")
                namespace["requests"].post.assert_not_called()
                namespace["print"].assert_called()

    def test_rich_status_is_sent_to_both_bots(self):
        tree = read_tree("rich_status_check.py")
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        branch = next(
            n for n in ast.walk(main) if isinstance(n, ast.If)
            and any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "get"
                    and isinstance(child.func.value, ast.Call)
                    and isinstance(child.func.value.func, ast.Attribute)
                    and child.func.value.func.attr == "get"
                    and isinstance(child.func.value.func.value, ast.Name)
                    and child.func.value.func.value.id == "bot_cfg"
                    for child in ast.walk(n.test))
            and any(isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                    and child.func.id == "send_to_bot" for child in ast.walk(n))
        )
        sender = Mock()
        namespace = {"group_bot": SATISH, "bot_cfg": self.config, "group_msg": "report", "send_to_bot": sender}
        execute([branch], namespace)
        self.assertEqual([call.args[0] for call in sender.call_args_list], [SATISH, "rm_daily_txns_manav_bot"])

    def test_existing_sunday_pending_account_is_rerouted(self):
        tree = read_tree("withdraw_sunday.py")
        mapping = next(
            n for n in ast.walk(tree) if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "current_bot_by_user" for t in n.targets)
        )
        assignment = next(
            n for n in ast.walk(tree) if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                    and t.value.id == "r" and isinstance(t.slice, ast.Constant)
                    and t.slice.value == "bot" for t in n.targets)
        )
        namespace = {
            "_load": lambda filename: json.loads((BASE / filename).read_text()),
            "bot_cfg": self.config, "username": "R635536", "r": {},
            "acc": {"bot": "rm_daily_txns_manav_bot"},
        }
        execute([mapping, assignment], namespace)
        self.assertEqual(namespace["r"]["bot"], SATISH)

    def test_summary_includes_satish_total_and_account_error(self):
        main = next(n for n in read_tree("withdraw.py").body if isinstance(n, ast.FunctionDef) and n.name == "main")
        start = next(i for i, n in enumerate(main.body) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "withdrawal_date" for t in n.targets))
        error = {"bot": SATISH, "username": "R635536", "display_name": "Satish", "reason": "Private failure", "ui_msg": "Private site response"}
        sender = Mock()
        namespace = {
            "datetime": datetime, "timedelta": timedelta,
            "ordinal_day": lambda day: str(day),
            "group_inr_totals": {SATISH: 900}, "group_success_counts": {SATISH: 1},
            "group_label": lambda bot: bot.removeprefix("rm_daily_txns_").removesuffix("_bot").capitalize(),
            "results": [{}, error], "success_list": [{}], "skipped_list": [],
            "error_list": [error], "bot_cfg": self.config, "send_to_bot": sender,
        }
        execute(main.body[start:], namespace)
        message = sender.call_args.args[2]
        self.assertIn("Satish : ₹900", message)
        self.assertIn("Total : ₹900", message)
        self.assertIn("R635536", message)
        self.assertIn("Private failure", message)
        self.assertIn("Private site response", message)


if __name__ == "__main__":
    unittest.main()
