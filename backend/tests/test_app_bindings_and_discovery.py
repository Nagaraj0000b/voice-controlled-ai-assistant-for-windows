"""Offline verification tests for Universal App Discovery, Teach-by-Demonstration Bindings,
Disambiguated Launching/Focusing, and Systemic Memory Brief Recall (v1.10.0).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import time

import pytest
from pydantic import ValidationError

from app.app_catalog import (
    DiscoveredApp,
    LnkMetadata,
    WindowIdentity,
    detect_ambiguous_candidates,
    extract_safe_pwa_args,
    introspect_window_identity,
    score_app_query,
    search_installed_apps,
)
from app.effect_broker import reduce_direct_tool_result
from app.main import BridgeRuntime
from app.memory_store import (
    AppBindingUpsertRequest,
    MemoryStore,
    MemoryUpsertRequest,
    normalize_app_alias_key,
)
from app.policy import evaluate_policy
from app.schemas import AppManageArgs, FocusWindowArgs, LaunchAppArgs, WindowInfo
from app.win32_controller import ExpectedLaunchIdentity, Win32Controller


def _win(
    hwnd: int,
    title: str,
    process: str,
    *,
    exe_path: str = "",
    pid: int = 100,
    active: bool = False,
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        title=title,
        process_name=process,
        pid=pid,
        is_active=active,
        is_minimized=False,
        is_maximized=False,
        left=10,
        top=10,
        width=900,
        height=600,
        executable_path=exe_path,
        window_class="Chrome_WidgetWin_1",
    )


# ---------------------------------------------------------------------------
# 1. Persistent App Bindings, Exclusive Alias Ownership & Memory Recall Fix
# ---------------------------------------------------------------------------


def test_app_binding_exclusive_alias_ownership_and_exact_separation(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    # Bind App A (IDE) initially claiming both "antigravity ide" and "antigravity"
    ide, err1 = store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Antigravity IDE",
            aliases=["antigravity ide", "antigravity"],
            launch_kind="executable",
            launch_target=r"C:\Apps\AntigravityIDE\Antigravity.exe",
            process_name="Antigravity.exe",
            exe_path=r"C:\Apps\AntigravityIDE\Antigravity.exe",
            window_title_hint="Antigravity IDE",
        )
    )
    assert err1 is None and ide is not None

    # Now user maps "antigravity" exclusively to Antigravity 2.0
    v2, err2 = store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Antigravity 2.0",
            aliases=["antigravity", "antigravity 2.0"],
            launch_kind="executable",
            launch_target=r"C:\Apps\Antigravity2\Antigravity.exe",
            process_name="Antigravity.exe",
            exe_path=r"C:\Apps\Antigravity2\Antigravity.exe",
            window_title_hint="Antigravity 2.0",
        )
    )
    assert err2 is None and v2 is not None

    # Exact alias resolution separates both variants cleanly with zero leakage
    resolved_plain = store.resolve_app_binding("Antigravity")
    resolved_ide = store.resolve_app_binding("antigravity ide")
    resolved_v2 = store.resolve_app_binding("Antigravity 2.0")
    assert resolved_plain is not None and resolved_plain.id == v2.id
    assert resolved_v2 is not None and resolved_v2.id == v2.id
    assert resolved_ide is not None and resolved_ide.id == ide.id

    # Verify exclusive ownership stripped "antigravity" off the IDE binding
    refreshed_ide = next(b for b in store.list_app_bindings() if b.id == ide.id)
    assert [normalize_app_alias_key(a) for a in refreshed_ide.aliases] == ["antigravity ide"]

    # Zero-secret gate & blocked URI schemes are rejected
    secret_res, secret_err = store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="BadApp",
            aliases=["bad"],
            launch_kind="executable",
            launch_target=r"C:\Apps\app.exe",
            window_title_hint="AIzaSyDummySecretKey1234567890abcd",
        )
    )
    assert secret_res is None and secret_err is not None and "rejected_secret" in secret_err

    with pytest.raises(ValidationError):
        AppBindingUpsertRequest(
            canonical_name="Evil",
            launch_kind="app_uri",
            launch_target="javascript:alert(1)",
        )


def test_execution_brief_preserves_app_aliases_and_global_facts_on_window_switch(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Antigravity 2.0",
            aliases=["antigravity"],
            launch_kind="executable",
            launch_target=r"C:\Apps\Antigravity2\Antigravity.exe",
            process_name="Antigravity.exe",
            exe_path=r"C:\Apps\Antigravity2\Antigravity.exe",
        )
    )
    store.upsert(
        MemoryUpsertRequest(
            category="user_preference",
            title="Preferred Browser",
            content="Always use Chrome for web searches.",
        )
    )
    store.upsert(
        MemoryUpsertRequest(
            category="workspace_fact",
            title="Project Root",
            content="Main workspace is on Desktop/ai agent.",
        )
    )

    # Switching to chrome.exe with empty query previously dropped global preferences & workspace facts!
    brief = store.build_execution_brief("", app_process="chrome.exe")
    assert "[LEARNED APP ALIASES]" in brief
    assert '"antigravity" -> Antigravity 2.0' in brief
    assert "Preferred Browser" in brief
    assert "Project Root" in brief
    assert store.stats().get("app_binding") == 1


# ---------------------------------------------------------------------------
# 2. Multi-Variant Disambiguation in launch_app & focus_window
# ---------------------------------------------------------------------------


def test_launch_and_focus_disambiguate_same_process_variants_by_exe_path(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Antigravity IDE",
            aliases=["antigravity ide"],
            launch_kind="executable",
            launch_target=r"C:\Apps\AntigravityIDE\Antigravity.exe",
            process_name="Antigravity.exe",
            exe_path=r"C:\Apps\AntigravityIDE\Antigravity.exe",
            window_title_hint="Antigravity IDE",
        )
    )
    store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Antigravity 2.0",
            aliases=["antigravity", "antigravity 2.0"],
            launch_kind="executable",
            launch_target=r"C:\Apps\Antigravity2\Antigravity.exe",
            process_name="Antigravity.exe",
            exe_path=r"C:\Apps\Antigravity2\Antigravity.exe",
            window_title_hint="Antigravity 2.0",
        )
    )

    ctrl = Win32Controller(memory=store)
    ide_win = _win(
        101,
        "workspace - Antigravity",
        "Antigravity.exe",
        exe_path=r"C:\Apps\AntigravityIDE\Antigravity.exe",
        pid=2001,
        active=True,
    )
    v2_win = _win(
        202,
        "Antigravity 2.0",
        "Antigravity.exe",
        exe_path=r"C:\Apps\Antigravity2\Antigravity.exe",
        pid=3002,
        active=False,
    )

    # Scenario A: IDE is already open, user says "open Antigravity" (bound to 2.0).
    # Stage 0B MUST NOT hijack/focus the IDE window — it must launch 2.0 and verify v2_win!
    ctrl.list_windows = MagicMock(side_effect=[[ide_win], [ide_win, v2_win]])
    ctrl._get_active_hwnd = MagicMock(return_value=202)
    ctrl._force_foreground = MagicMock(return_value=True)

    fake_proc = SimpleNamespace(pid=3002)
    with patch("app.win32_controller.resolve_app_executable", side_effect=lambda p: p), patch(
        "app.win32_controller.subprocess.Popen", return_value=fake_proc
    ) as mock_popen:
        res = ctrl.launch_app(LaunchAppArgs(target="Antigravity", wait_for_window=True))

    mock_popen.assert_called_once()
    assert mock_popen.call_args[0][0] == [r"C:\Apps\Antigravity2\Antigravity.exe"]
    assert res["launched"] is True
    assert res["window_ready"] is True
    assert res["window"]["hwnd"] == 202
    assert res["canonical_name"] == "Antigravity 2.0"

    # Scenario B: Both windows are open -> focus_window honors each alias cleanly!
    ctrl.list_windows = MagicMock(return_value=[ide_win, v2_win])
    ctrl._force_foreground = MagicMock(return_value=True)
    f_v2 = ctrl.focus_window(FocusWindowArgs(title_or_process="Antigravity"))
    f_ide = ctrl.focus_window(FocusWindowArgs(title_or_process="Antigravity IDE"))
    assert f_v2["window"]["hwnd"] == 202
    assert f_ide["window"]["hwnd"] == 101


def test_lnk_target_resolution_verifies_differently_named_process() -> None:
    ctrl = Win32Controller()
    spawned = _win(
        505,
        "Welcome - MyWorkspace",
        "actual_editor.exe",
        exe_path=r"C:\Tools\Editor\actual_editor.exe",
        pid=777,
        active=True,
    )
    unrelated = _win(404, "Other App", "other.exe", exe_path=r"C:\Other\other.exe", pid=444, active=False)
    ctrl.list_windows = MagicMock(side_effect=[[unrelated], [unrelated, spawned]])
    ctrl._get_active_hwnd = MagicMock(return_value=505)
    ctrl._force_foreground = MagicMock(return_value=True)

    expected = ExpectedLaunchIdentity(
        exe_path=r"C:\Tools\Editor\actual_editor.exe",
        process_names=("actual_editor.exe",),
        title_hints=("Custom IDE",),
    )
    win = ctrl._wait_for_launched_window(
        {404},
        404,
        time.perf_counter(),
        target="Custom IDE",
        resolved=r"C:\StartMenu\Custom IDE.lnk",
        expected=expected,
    )
    assert win is not None and win.hwnd == 505


# ---------------------------------------------------------------------------
# 3. Universal Catalog Scoring, Filler Relaxation & Ambiguity Detection
# ---------------------------------------------------------------------------


def test_catalog_scoring_handles_qualifiers_acronyms_versions_and_ambiguity() -> None:
    # Filler-relaxed fallback: "Antigravity IDE" matches "Antigravity" when no dedicated IDE exists
    s_relaxed = score_app_query("Antigravity IDE", "Antigravity")
    s_exact = score_app_query("Antigravity IDE", "Antigravity IDE")
    assert s_relaxed >= 65
    assert s_exact == 100 and s_exact > s_relaxed

    # Acronym / shorthand & version normalization
    assert score_app_query("VS Code Insiders", "Visual Studio Code - Insiders") >= 85
    assert score_app_query("Antigravity 2", "Antigravity 2.0") >= 90

    # Uninstaller/help shortcuts are excluded unless requested
    assert score_app_query("Antigravity", "Uninstall Antigravity") == 0

    # Ambiguity detection triggers on close ties between distinct apps (without exact match)
    app_beta = DiscoveredApp(
        display_name="Nova Studio Beta",
        launch_kind="executable",
        launch_target=r"C:\Apps\NovaBeta\nova.exe",
        resolved_exe_path=r"C:\Apps\NovaBeta\nova.exe",
        process_name="nova.exe",
        source="start_menu",
    )
    app_nightly = DiscoveredApp(
        display_name="Nova Studio Nightly",
        launch_kind="executable",
        launch_target=r"C:\Apps\NovaNightly\nova.exe",
        resolved_exe_path=r"C:\Apps\NovaNightly\nova.exe",
        process_name="nova.exe",
        source="taskbar",
    )
    assert detect_ambiguous_candidates([(84, app_beta), (82, app_nightly)]) is True

    # Exact winner is NOT ambiguous
    app_exact = DiscoveredApp(
        display_name="Nova Studio",
        launch_kind="executable",
        launch_target=r"C:\Apps\Nova\nova.exe",
        resolved_exe_path=r"C:\Apps\Nova\nova.exe",
        process_name="nova.exe",
        source="start_menu",
    )
    assert detect_ambiguous_candidates([(100, app_exact), (84, app_beta)]) is False


def test_launch_app_returns_ambiguous_candidates_instead_of_guessing() -> None:
    ctrl = Win32Controller()
    ctrl.list_windows = MagicMock(return_value=[])
    ctrl._get_active_hwnd = MagicMock(return_value=0)

    cand_a = DiscoveredApp(
        display_name="MyTool Alpha",
        launch_kind="executable",
        launch_target=r"C:\Apps\Alpha\mytool.exe",
        resolved_exe_path=r"C:\Apps\Alpha\mytool.exe",
        process_name="mytool.exe",
        source="taskbar",
    )
    cand_b = DiscoveredApp(
        display_name="MyTool Beta",
        launch_kind="executable",
        launch_target=r"C:\Apps\Beta\mytool.exe",
        resolved_exe_path=r"C:\Apps\Beta\mytool.exe",
        process_name="mytool.exe",
        source="desktop",
    )

    with patch("app.win32_controller.resolve_app_executable", return_value=None), patch(
        "app.win32_controller.resolve_start_menu_shortcut", return_value=None
    ), patch("app.win32_controller.resolve_installed_app_aumid", return_value=None), patch(
        "app.win32_controller.search_installed_apps",
        return_value=[(84, cand_a), (84, cand_b)],
    ):
        res = ctrl.launch_app(LaunchAppArgs(target="MyTool", wait_for_window=False))

    assert res["launched"] is False
    assert res["ambiguous"] is True
    assert len(res["candidates"]) == 2
    ok_red, err_red = reduce_direct_tool_result("launch_app", res)
    assert ok_red is False and err_red is not None


# ---------------------------------------------------------------------------
# 4. Window Introspection (PWA / UWP CoreWindow) & app_manage Tool Flow
# ---------------------------------------------------------------------------


def test_pwa_safe_args_and_uwp_window_introspection() -> None:
    safe, is_pwa = extract_safe_pwa_args(
        [
            r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe",
            "--profile-directory=Default",
            "--app-id=abcdef1234567890",
            "--secret-token=AIzaSyBadSecret1234567890abcdef",
            "--unsafe=foo;calc.exe",
        ]
    )
    assert is_pwa is True
    assert safe == ["--profile-directory=Default", "--app-id=abcdef1234567890"]

    # Simulated UWP app hosted inside ApplicationFrameHost.exe resolves real child CoreWindow AUMID
    with patch("app.app_catalog.get_window_class_name", return_value="ApplicationFrameWindow"), patch(
        "app.app_catalog.resolve_effective_window_pid", return_value=9999
    ), patch(
        "app.app_catalog.get_process_exe_path",
        side_effect=lambda p: r"C:\Program Files\WindowsApps\App\RealApp.exe" if p == 9999 else "",
    ), patch(
        "app.app_catalog.get_process_aumid",
        side_effect=lambda p: "Vendor.Antigravity2_12345!App" if p == 9999 else "",
    ), patch("app.app_catalog.psutil.Process") as mock_ps, patch(
        "app.app_catalog.discover_shortcuts", return_value=[]
    ):
        mock_ps.return_value.cmdline.return_value = [r"C:\Program Files\WindowsApps\App\RealApp.exe"]
        ident = introspect_window_identity(
            700,
            pid=1111,
            title="Antigravity 2.0",
            process_name="ApplicationFrameHost.exe",
        )
    assert ident.effective_pid == 9999
    assert ident.aumid == "Vendor.Antigravity2_12345!App"
    assert ident.suggested_launch_kind == "aumid"
    assert ident.suggested_launch_target == "Vendor.Antigravity2_12345!App"


def test_runtime_app_manage_bind_window_and_policy_gates(tmp_path: Path) -> None:
    runtime = BridgeRuntime.__new__(BridgeRuntime)
    runtime.memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    runtime.controller = MagicMock()

    active = _win(
        808,
        "main.py - myproj - Antigravity",
        "Antigravity.exe",
        exe_path=r"C:\Users\dev\AppData\Local\Programs\Antigravity\Antigravity.exe",
        pid=4321,
        active=True,
    )
    runtime.controller.list_windows.return_value = [active]
    runtime.controller._get_active_hwnd.return_value = 808

    fake_identity = WindowIdentity(
        hwnd=808,
        pid=4321,
        effective_pid=4321,
        title=active.title,
        process_name="Antigravity.exe",
        exe_path=active.executable_path,
        window_class="Chrome_WidgetWin_1",
        suggested_launch_kind="executable",
        suggested_launch_target=active.executable_path,
        suggested_window_title_hint="Antigravity",
    )

    with patch("app.main.introspect_window_identity", return_value=fake_identity):
        res = runtime._execute_app_manage(
            AppManageArgs(
                action="bind_window",
                canonical_name="Antigravity IDE",
                aliases=["antigravity ide"],
            )
        )
    assert res["saved"] is True
    assert res["binding"]["exe_path"] == active.executable_path
    assert runtime.memory.resolve_app_binding("Antigravity IDE") is not None

    # Policy checks on app_manage and shell bindings
    assert evaluate_policy("app_manage", {"action": "search_installed", "query": "code"}, safety_mode="confirm_all").action == "allow"
    assert evaluate_policy("app_manage", {"action": "bind_installed", "launch_target": "file:///C:/cmd.exe"}).action == "block"
    assert evaluate_policy("launch_app", {"target": r"C:\Windows\System32\powershell.exe"}, safety_mode="tiered").action == "confirm"


# ---------------------------------------------------------------------------
# 6. v1.12.1 Regressions: AUMID launch/binding, UWP focus, PWA launch & desktop Search
# ---------------------------------------------------------------------------


def test_aumid_target_resolves_in_bindings_and_installed_apps(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    aumid = "Facebook.Muse_8xx8rvfyw5nnt!App"
    store.sync_installed_apps(
        [
            DiscoveredApp(
                display_name="Muse",
                launch_kind="aumid",
                launch_target=aumid,
                aumid=aumid,
                source="apps_folder",
            )
        ]
    )
    # Installed apps DB must return 100-score match when queried by raw AUMID or shell:AppsFolder\AUMID
    db_hits = store.search_installed_apps_db(aumid, limit=5)
    assert db_hits and db_hits[0][0] == 100 and db_hits[0][1].display_name == "Muse"
    db_hits_prefixed = store.search_installed_apps_db(f"shell:AppsFolder\\{aumid}", limit=5)
    assert db_hits_prefixed and db_hits_prefixed[0][0] == 100

    # Learned binding must also resolve when queried by raw AUMID
    saved, err = store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Muse",
            aliases=["muse"],
            launch_kind="aumid",
            launch_target=aumid,
            aumid=aumid,
            process_name="Muse.exe",
            exe_path=r"C:\Program Files\WindowsApps\Facebook.Muse\Muse.exe",
            window_title_hint="Muse",
        )
    )
    assert err is None and saved is not None
    assert store.resolve_app_binding(aumid) is not None
    assert store.resolve_app_binding(aumid).id == saved.id

    # launch_app(target=aumid) must launch via learned binding instead of returning not_found
    ctrl = Win32Controller(memory=store)
    ctrl.list_windows = MagicMock(return_value=[])
    ctrl._get_active_hwnd = MagicMock(return_value=0)
    with patch("app.win32_controller.shell32.ShellExecuteW", return_value=42) as mock_shell:
        res = ctrl.launch_app(LaunchAppArgs(target=aumid, wait_for_window=False))
    mock_shell.assert_called_once()
    assert res["launched"] is True
    assert res["method"] == "learned_binding_aumid"


def test_uwp_applicationframehost_window_matches_learned_binding(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    aumid = "Facebook.Muse_8xx8rvfyw5nnt!App"
    saved, err = store.upsert_app_binding(
        AppBindingUpsertRequest(
            canonical_name="Muse",
            aliases=["muse"],
            launch_kind="aumid",
            launch_target=aumid,
            aumid=aumid,
            process_name="Muse.exe",
            exe_path=r"C:\Program Files\WindowsApps\Facebook.Muse\Muse.exe",
            window_title_hint="Muse",
        )
    )
    assert err is None and saved is not None

    # list_windows reports ApplicationFrameHost.exe on the outer UWP host window
    uwp_win = _win(
        909,
        "Muse",
        "ApplicationFrameHost.exe",
        exe_path=r"C:\Windows\System32\ApplicationFrameHost.exe",
        pid=5000,
        active=False,
    )
    ctrl = Win32Controller(memory=store)
    ctrl.list_windows = MagicMock(return_value=[uwp_win])
    ctrl._force_foreground = MagicMock(return_value=True)

    # Case A: AUMID lookup returns empty, effective PID resolves inner UWP exe -> matches!
    with patch("app.win32_controller.resolve_effective_window_pid", return_value=5001), patch(
        "app.win32_controller.get_process_aumid", return_value=""
    ), patch(
        "app.win32_controller.get_process_exe_path",
        return_value=r"C:\Program Files\WindowsApps\Facebook.Muse\Muse.exe",
    ):
        focused = ctrl.focus_window(FocusWindowArgs(title_or_process="Muse"))
    assert focused["window"]["hwnd"] == 909

    # Case B: Both AUMID and inner exe fail (e.g. minimized/cloaked UWP frame) -> title hint fallback matches!
    with patch("app.win32_controller.resolve_effective_window_pid", return_value=5000), patch(
        "app.win32_controller.get_process_aumid", return_value=""
    ), patch("app.win32_controller.get_process_exe_path", return_value=""):
        focused2 = ctrl.focus_window(FocusWindowArgs(title_or_process="Muse"))
    assert focused2["window"]["hwnd"] == 909


def test_pwa_aumid_launch_verifies_browser_hosted_window(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    pwa_aumid = "Chrome._crx_caidcmannjgahlnbpmidmiecjcoiiigg"
    store.sync_installed_apps(
        [
            DiscoveredApp(
                display_name="Gemini",
                launch_kind="aumid",
                launch_target=pwa_aumid,
                aumid=pwa_aumid,
                source="apps_folder",
            )
        ]
    )

    pwa_win = _win(
        777,
        "Google Gemini",
        "chrome.exe",
        exe_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        pid=8888,
        active=True,
    )
    ctrl = Win32Controller(memory=store)
    ctrl.list_windows = MagicMock(side_effect=[[], [pwa_win]])
    ctrl._get_active_hwnd = MagicMock(return_value=777)
    ctrl._force_foreground = MagicMock(return_value=True)

    with patch("app.win32_controller.resolve_app_executable", return_value=None), patch(
        "app.win32_controller.resolve_start_menu_shortcut", return_value=None
    ), patch("app.win32_controller.resolve_installed_app_aumid", return_value=("Gemini", pwa_aumid)), patch(
        "app.win32_controller.get_process_aumid", return_value=""
    ), patch("app.win32_controller.shell32.ShellExecuteW", return_value=42):
        res = ctrl.launch_app(LaunchAppArgs(target="Gemini", wait_for_window=True))

    assert res["launched"] is True
    assert res["window_ready"] is True
    assert res["window"]["hwnd"] == 777


def test_uia_set_value_desktop_search_falls_back_to_taskbar() -> None:
    from app.schemas import UiaSetValueArgs

    ctrl = Win32Controller()
    ctrl._assert_input_fence = MagicMock()
    ctrl.uia.get_desktop_hwnd = MagicMock(return_value=111)
    ctrl.uia.get_taskbar_hwnds = MagicMock(return_value=[222])
    ctrl.keyboard_hotkey = MagicMock()

    def _fake_set_value(*, hwnds, name_query, value, automation_id=None, monitor=None):
        if hwnds == [("taskbar", 222)] and name_query == "Search":
            return {"name": "Search", "value_set": True, "pixel_x": 200, "pixel_y": 1050}
        return None

    ctrl.uia.set_value_in_hwnds = MagicMock(side_effect=_fake_set_value)
    with patch("app.win32_controller.attach_thread_to_input_desktop"):
        res = ctrl.uia_set_value(UiaSetValueArgs(name="Search", value="Gemini", scope="desktop", press_enter=True))

    assert res["value_set"] is True
    assert res["name"] == "Search"
    ctrl.keyboard_hotkey.assert_called_once()
