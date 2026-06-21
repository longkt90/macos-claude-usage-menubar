"""Claude Code usage tracker — a macOS menu bar app built with rumps.

Run with:  python -m claude_usage.app   (or: python claude_usage/app.py)

Shows today's token usage in the menu bar. The dropdown breaks usage down per
chat session. Toggle "Debug analytics" to surface which prompts, tools, and
skills are responsible for the heaviest token usage.
"""

from __future__ import annotations

import json
from pathlib import Path

import rumps

from .tracker import UsageTracker, humanize

CONFIG_PATH = Path.home() / ".claude-usage-tracker.json"
REFRESH_SECONDS = 5


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg))
    except OSError:
        pass


class ClaudeUsageApp(rumps.App):
    def __init__(self):
        super().__init__("Claude", title="⚡ …", quit_button=None)
        self.tracker = UsageTracker()
        cfg = _load_config()
        self.debug = bool(cfg.get("debug", False))
        self.privacy = bool(cfg.get("privacy", False))
        self._aliases: dict[str, str] = {}  # real project name -> "projectN"
        self.timer = rumps.Timer(self._tick, REFRESH_SECONDS)
        self.timer.start()
        self._tick(None)  # populate immediately

    # ---- refresh loop -----------------------------------------------------

    def _tick(self, _sender):
        try:
            self.tracker.refresh()
        except Exception as exc:  # never let a parse error kill the menu bar
            self.title = "⚡ err"
            self.menu.clear()
            self.menu = [rumps.MenuItem(f"Error: {exc}"), None, self._quit_item()]
            return
        self._render()

    def _render(self):
        if self.privacy:
            # Stable, deterministic aliases so the same project keeps the same
            # number across refreshes (sorted by real name).
            self._aliases = {
                p: f"project{i + 1}"
                for i, p in enumerate(
                    sorted({s.project for s in self.tracker.sessions.values()})
                )
            }
        tokens, cost, n = self.tracker.today_totals()
        self.title = f"⚡ {humanize(tokens)}  ${cost:.2f}"

        items = [
            rumps.MenuItem(f"Today: {humanize(tokens)} tokens · ${cost:.2f} · {n} sessions"),
            None,
        ]
        items += self._active_section()
        items += [None]
        items.append(self._recent_section())
        if self.debug:
            items += [None]
            items.append(self._debug_section())
        items += [
            None,
            self._debug_toggle(),
            self._privacy_toggle(),
            self._refresh_item(),
            None,
            self._quit_item(),
        ]

        self.menu.clear()
        self.menu = items

    # ---- privacy masking --------------------------------------------------

    def _pname(self, project: str) -> str:
        """Project name, aliased to projectN when privacy mode is on."""
        if self.privacy:
            return self._aliases.get(project, "project?")
        return project

    def _mask(self, text: str, fallback: str = "…") -> str:
        """Hide free-text (prompt/title/branch) that could leak project info."""
        return fallback if self.privacy else text

    # ---- sections ---------------------------------------------------------

    def _active_section(self) -> list:
        s = self.tracker.active_session()
        if not s:
            return [rumps.MenuItem("No active session")]
        header = rumps.MenuItem(
            f"Active · {self._pname(s.project)}  ({humanize(s.tokens)} tok · ${s.cost:.2f})"
        )
        sub = rumps.MenuItem(f"  {self._mask(s.title(), s.short_id())}")
        branch = rumps.MenuItem(f"  branch: {self._mask(s.git_branch or '—')}")
        return [header, sub, branch]

    def _recent_section(self) -> rumps.MenuItem:
        root = rumps.MenuItem("Recent sessions")
        for s in self.tracker.recent_sessions(12):
            label = f"{self._pname(s.project)} · {humanize(s.tokens)} tok · ${s.cost:.2f}"
            node = rumps.MenuItem(label)
            node.add(rumps.MenuItem(f"id: {s.short_id()}"))
            node.add(rumps.MenuItem(f"title: {self._mask(s.title(), s.short_id())}"))
            node.add(rumps.MenuItem(f"output: {humanize(s.output_tokens)} tok"))
            node.add(rumps.MenuItem(f"last: {s.last_ts[:19].replace('T', ' ')}"))
            # Per-session top prompts so the breakdown is always one level away.
            top = sorted(s.by_prompt.values(), key=lambda b: b.tokens, reverse=True)[:3]
            if top:
                node.add(rumps.separator)
                for b in top:
                    node.add(rumps.MenuItem(f"  {humanize(b.tokens)} · {self._mask(b.label)}"))
            root.add(node)
        if not root._menu.numberOfItems():
            root.add(rumps.MenuItem("none"))
        return root

    def _debug_section(self) -> rumps.MenuItem:
        root = rumps.MenuItem("🔍 Debug analytics")

        prompts = rumps.MenuItem("Heaviest prompts")
        for s, b in self.tracker.top_prompts(8):
            prompts.add(
                rumps.MenuItem(
                    f"{humanize(b.tokens)} · {self._pname(s.project)}: {self._mask(b.label)}"
                )
            )
        if not prompts._menu.numberOfItems():
            prompts.add(rumps.MenuItem("none"))
        root.add(prompts)

        tools = rumps.MenuItem("Heaviest tools (result tokens)")
        for b in self.tracker.top_tools(10):
            tools.add(
                rumps.MenuItem(
                    f"{b.label}: ~{humanize(b.result_tokens)} tok · {b.calls} calls"
                )
            )
        if not tools._menu.numberOfItems():
            tools.add(rumps.MenuItem("none"))
        root.add(tools)

        skills = rumps.MenuItem("Skills used")
        for b in self.tracker.top_skills(10):
            skills.add(rumps.MenuItem(f"{b.label}: {b.calls} calls"))
        if not skills._menu.numberOfItems():
            skills.add(rumps.MenuItem("none"))
        root.add(skills)
        return root

    # ---- controls ---------------------------------------------------------

    def _debug_toggle(self) -> rumps.MenuItem:
        item = rumps.MenuItem("Debug mode", callback=self._toggle_debug)
        item.state = 1 if self.debug else 0
        return item

    def _toggle_debug(self, sender):
        self.debug = not self.debug
        _save_config({"debug": self.debug, "privacy": self.privacy})
        self._render()

    def _privacy_toggle(self) -> rumps.MenuItem:
        item = rumps.MenuItem("Privacy mode (alias projects)", callback=self._toggle_privacy)
        item.state = 1 if self.privacy else 0
        return item

    def _toggle_privacy(self, sender):
        self.privacy = not self.privacy
        _save_config({"debug": self.debug, "privacy": self.privacy})
        self._render()

    def _refresh_item(self) -> rumps.MenuItem:
        return rumps.MenuItem("Refresh now", callback=lambda _: self._tick(None))

    def _quit_item(self) -> rumps.MenuItem:
        return rumps.MenuItem("Quit", callback=rumps.quit_application)


def main():
    ClaudeUsageApp().run()


if __name__ == "__main__":
    main()
