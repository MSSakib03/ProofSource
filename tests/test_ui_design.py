"""Design-system guards (UI audit): shared recipes stay shared, so the screens keep looking alike."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class ButtonRules(unittest.TestCase):
    def setUp(self):
        self.css = read("static", "src", "app.css")
        self.page = read("templates", "index.html")

    def test_secondary_rule_leaves_special_buttons_alone(self):
        # The pale-blue secondary rule must not swallow these, or "ghost" looks like a normal button.
        chain = [l for l in self.css.splitlines() if l.lstrip().startswith(".ps-btn:not(.ps-btn-primary)")]
        self.assertTrue(chain)
        for line in chain:
            for cls in ("ps-btn-ghost", "ps-btn-outline-danger", "ps-btn-outline-warn", "ps-btn-static-success"):
                self.assertIn(":not(." + cls + ")", line)

    def test_no_hand_built_coloured_buttons(self):
        # Every solid red / green button comes from the shared classes, not a pile of utilities.
        for m in re.finditer(r"<button[^>]*class=\"[^\"]*(?<![:\w-])bg-(?:rose|emerald|amber)-[6-7]00\b[^\"]*\"", self.page):
            self.fail("hand-built coloured button: " + m.group(0)[:120])

    def test_review_decisions_share_one_size(self):
        for cls in ("ps-btn-outline-danger", "ps-btn-success"):          # the panel: Reject and Accept
            self.assertRegex(self.page, r"ps-btn ps-btn-lg ps-btn-wrap " + cls)

    def test_close_buttons_use_an_icon_not_a_glyph(self):
        self.assertNotIn("\u2715", self.page)


class SharedRecipes(unittest.TestCase):
    def setUp(self):
        self.css = read("static", "src", "app.css")
        self.page = read("templates", "index.html")

    def test_notices_use_the_callout(self):
        self.assertIn(".ps-callout", self.css)
        # the old one-off notice recipes are gone
        self.assertNotIn("rounded-xl px-4 py-2.5 border", self.page)
        self.assertNotIn("bg-amber-500/10 border border-amber-500/30", self.page)

    def test_table_headers_share_one_style(self):
        self.assertIn(".ps-thead", self.css)
        self.assertNotRegex(self.page, r"<th [^>]*class=\"[^\"]*\bpy-[\d.]+ px-4 font-(semibold|medium|bold)")

    def test_segmented_toggles_and_pane_tabs_use_one_active_colour(self):
        self.assertIn(".ps-seg > button.is-active", self.css)
        self.assertIn(".ps-pane-tab.is-active", self.css)
        self.assertNotIn("bg-ws-dark text-white", self.page)

    def test_needs_fix_is_orange_everywhere(self):
        self.assertIn(".ps-stat.is-needsfix", self.css)
        self.assertNotRegex(self.page, r"needs_fix[^\n]{0,40}bg-amber-500/15")

    def test_charts_scroll_instead_of_overlapping(self):
        self.assertNotIn("h-28 min-w-[320px]", self.page)
        self.assertIn("min-w-[2.5rem]", self.page)

    def test_tab_indicator_is_not_clipped(self):
        self.assertNotRegex(self.css, r"\.ps-tab\.is-active::after")
        self.assertIn("inset 0 -2px 0 var(--ps-progressive)", self.css)


if __name__ == "__main__":
    unittest.main()


class PageScript(unittest.TestCase):
    def test_dialog_selector_in_the_script_is_valid(self):
        # a directive name pasted into a CSS selector made the focus watcher throw
        page = read("templates", "index.html")
        self.assertNotIn('[role="dialog" v-dialog-focus]', page)
        self.assertIn("querySelectorAll('[role=\"dialog\"]')", page)
