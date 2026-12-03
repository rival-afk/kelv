#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Регрессионные тесты статической проверки Rust (ложные срабатывания)."""

import os
import unittest

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("POLZA_API", "test")
os.environ.setdefault(
    "DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".syntax-test.db")
)

import bot


class SyntaxCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bot.init_db()

    def check(self, code):
        return bot.syntax_check("src/main.rs", code)

    def test_tail_expression_without_semicolon_is_valid(self):
        # println!/return как последнее выражение блока — корректный Rust
        code = '''fn main() {
    println!("a")
}
fn f() -> u8 {
    return 1
}
'''
        self.assertEqual(self.check(code), [])

    def test_multiline_call_without_semicolon_in_tail_position(self):
        code = '''fn main() {
    println!("[TRN] {}: sender: {}, receiver: {}, amount: {}, currency: {}\\n",
             i, tr.sender, tr.receiver, tr.amount, tr.currency)
}
'''
        self.assertEqual(self.check(code), [])

    def test_missing_semicolon_in_middle_is_reported(self):
        code = '''fn main() {
    println!("a")
    println!("b");
}
'''
        self.assertIn("пропущена `;`", self.check(code)[0])

    def test_missing_semicolon_after_return_in_middle_is_reported(self):
        code = '''fn f() -> u8 {
    return 1
    let x = 2;
    x
}
'''
        self.assertIn("после `return` пропущена `;`", self.check(code)[0])

    def test_missing_semicolon_after_use(self):
        self.assertIn("после `use` пропущена `;`", self.check("use std::fmt::Write\n")[0])

    def test_unbalanced_bracket_is_reported(self):
        self.assertTrue(any("скобка" in x for x in self.check("fn f() {\n")))


if __name__ == "__main__":
    unittest.main()
