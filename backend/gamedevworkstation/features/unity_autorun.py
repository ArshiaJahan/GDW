"""Unity "runs on import" scanner: C# that executes by itself when Unity opens or recompiles a project.

Unity runs editor code with no click: `[InitializeOnLoad]`, `[InitializeOnLoadMethod]`, `[DidReloadScripts]`,
AssetPostprocessor / AssetModificationProcessor subclasses, `EditorApplication.update` / `delayCall` /
`projectChanged` hooks and so on. A cloned or agent-edited project can use that to run a program, call out to
the network or read secrets the moment it is opened. This module finds such code and asks before GDW opens Unity.

Scanned: every `.cs` under Assets/ and Packages/ that is Editor-only (an `Editor` folder, an asmdef limited to
the Editor platform, or any file that mentions UnityEditor / UNITY_EDITOR) and precompiled plugins in Editor
folders (can't be read: always a finding). Findings are `{"path", "kind", "label", "severity", "line",
"snippet"}`:
  kind trigger    code that runs automatically                      severity "review"
  kind api        Process.Start, System.Net / UnityWebRequest / HttpClient, File.Delete outside the project,
                  secret-like Environment.GetEnvironmentVariable, Assembly.Load*    "high" when the file also has
                  an automatic trigger or the API is Assembly.Load / a secret env var, else "note" (not blocking)
  kind injection  text aimed at an AI inside .asset / .prefab / .unity / .shader / .json   "high"
`[MenuItem]` alone is never a finding. Comments are ignored; `\\uXXXX` escapes are decoded first.

- `turn_end_findings(app, s, snapshot_id)`: findings this turn introduced (turn snapshot as the before state).
- `pending(app, folder)`: files with blocking findings whose current hash isn't approved (changed this turn or
  pulled in since). Approvals are `hook_trust` rows (project = resolved folder, path, kind "autorun").
- `unity_open_allowed(app, folder)`: None, or why Unity must not be opened on this folder yet.
- `guard_open(app, session, folder)`: the one call at each launch point; asks a card (kind "unity_autorun").
- `turn_end_review(app, s, snapshot_id)`: turn_end_findings + the same card.

Config ([security]): unity_autorun = true.
"""
from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

log = logging.getLogger("gdw.unity_autorun")

KIND_OK = "autorun"
APPROVAL_KIND = "unity_autorun"
MAX_CS_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_FILES = 40000
TEXT_EXTS = (".asset", ".prefab", ".unity", ".shader", ".json", ".rsp")
BINARY_EXTS = (".dll", ".so", ".dylib", ".bundle")
SCAN_ROOTS = ("Assets", "Packages")
TEXT_ROOTS = ("Assets", "Packages", "ProjectSettings")
BLOCKING = ("review", "high")


# ------------------------------------------------------------------------------------------ C# analysis


def _strip_comments(src: str) -> str:
    """Comments replaced by spaces (newlines kept so line numbers hold); strings and chars are left alone."""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        two = src[i:i + 2]
        if two == "//":
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif two == "/*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", src[i:j]))
            i = j
        elif c == '"' or two in ('@"', '$"') or src[i:i + 3] in ('$@"', '@$"'):
            verbatim = "@" in src[i:i + 3].split('"')[0]
            j = src.find('"', i) + 1
            while j < n:
                if verbatim and src[j] == '"':
                    if src[j:j + 2] == '""':
                        j += 2
                        continue
                    break
                if not verbatim and src[j] == "\\":
                    j += 2
                    continue
                if src[j] == '"':
                    break
                if not verbatim and src[j] == "\n":
                    break
                j += 1
            out.append(src[i:j + 1])
            i = j + 1
        elif c == "'":
            m = re.match(r"'(?:\\.|[^'\\\n])*'", src[i:])
            k = m.end() if m else 1
            out.append(src[i:i + k])
            i += k
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _unescape(src: str) -> str:
    """C# allows \\uXXXX / \\UXXXXXXXX in identifiers: decode them so `\\u0050rocess` is seen as `Process`."""
    def rep(m: re.Match) -> str:
        try:
            return chr(int(m.group(1) or m.group(2), 16))
        except (ValueError, OverflowError):
            return m.group(0)
    out = re.sub(r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})", rep, src)
    # Roslyn drops format characters inside identifiers: `Unity\u200bEditor` compiles as UnityEditor
    return re.sub("[\u00ad\u200b-\u200f\u2060-\u2064\ufeff]", "", out)


# attribute name (lower case, no "Attribute") -> why it runs by itself; found by parsing the [...] groups
_ATTR_TRIGGERS = {
    "initializeonload": "[InitializeOnLoad] code runs when Unity loads or recompiles",
    "initializeonloadmethod": "[InitializeOnLoad] code runs when Unity loads or recompiles",
    "didreloadscripts": "[DidReloadScripts] runs after every recompile",
    "runtimeinitializeonloadmethod": "[RuntimeInitializeOnLoadMethod] runs on play / start",
    "initializeonenterplaymode": "[InitializeOnEnterPlayMode] runs every time Play starts",
    "postprocessbuild": "[PostProcessBuild/Scene] runs during builds",
    "postprocessscene": "[PostProcessBuild/Scene] runs during builds",
    "scriptedimporter": "[ScriptedImporter] runs when an asset is imported",
    "moduleinitializer": "[ModuleInitializer] runs when the assembly loads",
}
_ALWAYS_ATTRS = {"executealways", "executeineditmode"}
# Run by themselves too, but common in ordinary game code: a trigger only together with a risky call (like
# [ExecuteAlways]). [RuntimeInitializeOnLoadMethod] runs on Play; serialization callbacks and OnValidate run when
# Unity loads or imports the asset, in the Editor.
_SOFT_ATTRS: dict[str, str] = {
    "overlay": "[Overlay] class is instantiated when the Scene view opens",
    "settingsprovider": "[SettingsProvider] runs when the settings window opens",
    "onopenasset": "[OnOpenAsset] runs when an asset is opened",
    "shaderincludepath": "[ShaderIncludePath] runs when shaders compile",
}
# Build / import callbacks Unity calls on its own: implementing one runs the code on every build or import.
_BUILD_CALLBACKS = re.compile(
    r"\b(?:IPreprocessBuild(?:WithReport)?|IPostprocessBuild(?:WithReport)?|IProcessScene(?:WithReport)?|"
    r"IPreprocessShaders|IPreprocessComputeShaders|IFilterBuildAssemblies|IPostBuildPlayerScriptDLLs|"
    r"IActiveBuildTargetChanged|IPostGenerateGradleAndroidProject|IUnityLinkerProcessor|IPostprocessLaunch|"
    r"IPreprocessBuildWithReportAndLaunch|ICustomBuildPlayerProcessor|IBuildPlayerScriptDLLs|"
    r"ILinkerProcessor|IUnityLinkerProcessor|IPreprocessBuildAsset)\b")
# AssetPostprocessor / AssetModificationProcessor hooks written in a class whose base lives in ANOTHER file.
_IMPORT_CALLBACK_DEF = re.compile(
    r"\b(?:static|void|override)\b[^;{}()=]*?\b(OnPostprocess\w+|OnPreprocess\w+|OnWill(?:Save|Create|Delete|Move)\w*|"
    r"OnGeneratedCSProjectFiles)\s*\(")
_SOFT_CODE = re.compile(r"\bISerializationCallbackReceiver\b|\bvoid\s+(?:OnValidate|OnAfterDeserialize|OnBeforeSerialize)\s*\(")
_ATTR_ITEM = re.compile(r"\s*(?:[A-Za-z_]\w*\s*:(?!:)\s*)?((?:[A-Za-z_]\w*\s*\.\s*)*)([A-Za-z_]\w*)")
# editor classes whose static events run code by themselves
_EVENTS = {
    "EditorApplication": r"update|delayCall|projectChanged|hierarchyChanged|playModeStateChanged|wantsToQuit|quitting|"
                         r"focusChanged|pauseStateChanged|hierarchyWindowItemOnGUI|projectWindowItemOnGUI|globalEventHandler|"
                         r"searchChanged|contextualPropertyMenu|modifierKeysChanged",
    "AssemblyReloadEvents": r"afterAssemblyReload|beforeAssemblyReload",
    "CompilationPipeline": r"compilationStarted|compilationFinished|assemblyCompilationStarted|assemblyCompilationFinished",
    "EditorSceneManager": r"sceneOpened|sceneOpening|sceneClosed|sceneClosing|sceneSaved|sceneSaving|newSceneCreated|"
                          r"activeSceneChangedInEditMode",
    "SceneView": r"duringSceneGui|beforeSceneGui|onSceneGUIDelegate",
    "Selection": r"selectionChanged",
    "Undo": r"undoRedoPerformed|postprocessModifications",
    "PrefabUtility": r"prefabInstanceUpdated",
}
_BASES = re.compile(r":\s*(?:[\w.]+\s*,\s*)*(?:\w+\s*\.\s*)*(AssetPostprocessor|AssetModificationProcessor)\b")
_USING_ALIAS = re.compile(r"\busing\s+(\w+)\s*=\s*(?:global\s*::\s*)?([\w.\s]+?)\s*;")
_USING_STATIC = re.compile(r"\busing\s+static\s+(?:global\s*::\s*)?([\w.\s]+?)\s*;")
_STR = re.compile(r"""(?:\$@|@\$|@)"(?:[^"]|"")*"|\$?"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")


def _blank_strings(code: str) -> str:
    """String and char literals replaced by spaces (newlines kept): brackets and names inside them mean nothing."""
    return _STR.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), code)


def _attributes(shape: str):
    """(lower-case attribute name, position) of every attribute in every balanced [...] group; `[A(1), B]`,
    `[assembly: B]`, groups spread over several lines and `]` inside an earlier argument (blanked string) all work."""
    stack: list[int] = []
    for i, c in enumerate(shape):
        if c == "[":
            stack.append(i)
        elif c == "]" and stack:
            s = stack.pop()
            depth, start = 0, s + 1
            for j in range(s + 1, i + 1):
                ch = shape[j] if j < i else ","
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    depth -= 1
                elif ch == "," and depth == 0:
                    m = _ATTR_ITEM.match(shape, start, j)
                    if m:
                        name = m.group(2).lower()
                        yield (name[:-9] if name.endswith("attribute") and len(name) > 9 else name), m.start(2)
                    start = j + 1


def _event_regex(shape: str) -> re.Pattern:
    """`EditorApplication.update`, through `using X = ...EditorApplication;` aliases and `using static` bare members."""
    alts = []
    for cls, members in _EVENTS.items():
        names = [cls] + [a for a, t in ((m.group(1), re.sub(r"\s+", "", m.group(2))) for m in _USING_ALIAS.finditer(shape))
                         if t.rsplit(".", 1)[-1] == cls]
        alts.append(r"\b(?:" + "|".join(map(re.escape, names)) + r")\s*\.\s*(?:" + members + r")\b")
        for m in _USING_STATIC.finditer(shape):
            if re.sub(r"\s+", "", m.group(1)).rsplit(".", 1)[-1] == cls:
                alts.append(r"(?<![\w.])(?:" + members + r")\s*(?:\+=|=(?!=))")
    return re.compile("|".join(alts))

_ENV = re.compile(r"""\bEnvironment\s*\.\s*GetEnvironmentVariable(?:s)?\s*\(\s*(?:"([^"]*)")?""")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASS|CRED|AUTH|COOKIE|SESSION|SSH|AWS|GITHUB|NPM|ANTHROPIC|OPENAI|API", re.IGNORECASE)
_DEL = re.compile(r"""\b(?:System\s*\.\s*IO\s*\.\s*)?(?:File|Directory)\s*\.\s*Delete\s*\(\s*(@?"[^"]*")?""")
_ABS_WRITE = re.compile(r"""\bFile\s*\.\s*(?:Append|Write|Copy|Move|Replace|Create|Open)\w*\s*\(\s*\$?@?"(?:/|~|[A-Za-z]:\\)""")
_APIS: list[tuple[re.Pattern, str, bool]] = [  # (pattern, label, strong: dangerous even without a trigger)
    (re.compile(r"\bProcess\s*\.\s*Start\b|\bnew\s+(?:System\s*\.\s*Diagnostics\s*\.\s*)?Process\s*\(|\bProcessStartInfo\b|"
                r"System\.Diagnostics\.Process"), "starts a program (Process.Start)", False),
    (re.compile(r"\bSystem\s*\.\s*Net\b|\bUnityWebRequest\b|\bHttpClient\b|\bWebClient\b|\bTcpClient\b|\bUdpClient\b|"
                r"\bWebSocket\b|\bHttpWebRequest\b"), "network access (System.Net / UnityWebRequest / HttpClient)", False),
    (re.compile(r"\bAssembly\s*\.\s*(?:Load|LoadFrom|LoadFile|UnsafeLoadFrom|LoadWithPartialName)\s*\("),
     "loads an assembly at runtime (Assembly.Load)", True),
]


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _snip(code: str, pos: int) -> str:
    ln = code[code.rfind("\n", 0, pos) + 1:code.find("\n", pos) if code.find("\n", pos) >= 0 else None]
    return re.sub(r"\s+", " ", ln).strip()[:140]


def analyze_cs(rel: str, text: str) -> list[dict]:
    """Findings of one C# file (see the module docstring). Pure."""
    code = _strip_comments(_unescape(text))
    code = re.sub(r"@(?=[A-Za-z_])", " ", code)  # verbatim identifiers: @InitializeOnLoad is InitializeOnLoad
    code = re.sub(r"\bglobal\s*::\s*", "", code)  # [global::UnityEditor.InitializeOnLoad] is [UnityEditor.InitializeOnLoad]
    shape = _blank_strings(code)  # same offsets; what is inside a string literal is never code
    out: list[dict] = []
    # `using Init = UnityEditor.InitializeOnLoadAttribute;` / `using AP = UnityEditor.AssetPostprocessor;`
    aliases: dict[str, str] = {}
    for m in _USING_ALIAS.finditer(shape):
        target = re.sub(r"\s+", "", m.group(2)).rsplit(".", 1)[-1].lower()
        aliases[m.group(1).lower()] = target[:-9] if target.endswith("attribute") and len(target) > 9 else target

    def add(kind: str, label: str, sev: str, pos: int) -> None:
        out.append({"path": rel, "kind": kind, "label": label, "severity": sev, "line": _line_of(code, pos),
                    "snippet": _snip(code, pos)})

    trig = False
    always = -1
    soft: tuple[str, int] | None = None
    native = []
    for name, pos in _attributes(shape):
        name = aliases.get(name, name)
        if name in _ATTR_TRIGGERS:
            trig = True
            add("trigger", _ATTR_TRIGGERS[name], "review", pos)
        elif name in _ALWAYS_ATTRS and always < 0:
            always = pos
        elif name in _SOFT_ATTRS and soft is None:
            soft = (_SOFT_ATTRS[name], pos)
        elif name == "dllimport":
            native.append(pos)
    if soft is None and (m := _SOFT_CODE.search(shape)):
        soft = ("serialization callback / OnValidate with side effects runs when Unity loads the asset", m.start())
    base_names = {"assetpostprocessor", "assetmodificationprocessor"}
    alias_bases = [a for a, t in aliases.items() if t in base_names]
    bases_rx = _BASES if not alias_bases else re.compile(
        _BASES.pattern[:-len(r")\b")] + "|" + "|".join(map(re.escape, alias_bases)) + r")\b", re.I)
    flagged_classes = set()
    for m in bases_rx.finditer(shape):
        trig = True
        add("trigger", "AssetPostprocessor / AssetModificationProcessor subclass runs on every import or save", "review", m.start())
        if cm := re.search(r"class\s+(\w+)[^{;]*$", shape[max(0, m.start() - 200):m.start() + 1]):
            flagged_classes.add(cm.group(1))
    for cls in flagged_classes:  # a class deriving from a flagged class in this file runs the same way
        for m in re.finditer(r"class\s+\w+\s*:\s*(?:[\w.]+\s*,\s*)*" + re.escape(cls) + r"\b", shape):
            add("trigger", f"subclass of {cls} runs on every import or save", "review", m.start())
    for m in _BUILD_CALLBACKS.finditer(shape):
        trig = True
        add("trigger", "build / scene / shader callback interface runs during builds", "review", m.start())
    for m in _IMPORT_CALLBACK_DEF.finditer(shape):
        trig = True
        add("trigger", f"{m.group(1)} import / save callback runs on every import or save", "review", m.start(1))
    for m in _event_regex(shape).finditer(shape):
        trig = True
        add("trigger", "editor event hook runs by itself", "review", m.start())
    apis: list[tuple[str, str, bool, int]] = []  # (label, severity if no trigger, strong, pos)
    for m in _ENV.finditer(code):
        name = m.group(1)
        if name is None or _SECRET_NAME.search(name):  # a computed name or GetEnvironmentVariables() can't be vouched for
            apis.append(("reads an environment variable that may hold a secret", "high", True, m.start()))
    for m in _DEL.finditer(code):
        arg = m.group(1) or ""
        lit = arg.lstrip("@").strip('"')
        if not (lit.startswith(("Assets/", "Temp/", "Library/")) and ".." not in lit):
            apis.append(("File.Delete / Directory.Delete outside a known project path", "note", False, m.start()))
    for m in _ABS_WRITE.finditer(code):
        apis.append(("writes or copies a file at an absolute / home path", "high", True, m.start()))
    for rx, label, strong in _APIS:
        for m in rx.finditer(code):
            apis.append((label, "note", strong, m.start()))
    for pos in native:  # P/Invoke: native code (libc system(), dlopen ...) is beyond every other check here
        apis.append(("calls native code ([DllImport])", "high", True, pos))
    if always >= 0 and apis and not trig:  # [ExecuteAlways] alone is everywhere; with these calls it runs in the Editor
        trig = True
        add("trigger", "[ExecuteAlways] / [ExecuteInEditMode] component with side effects runs in the Editor", "review", always)
    if soft is not None and apis and not trig:
        trig = True
        add("trigger", soft[0], "review", soft[1])
    for label, sev, strong, pos in apis:
        add("api", label, "high" if (trig or strong) else sev, pos)
    seen, uniq = set(), []
    for f in out:  # one finding per (label, line)
        k = (f["label"], f["line"])
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    return uniq


# ------------------------------------------------------------------------------------------ injection text

_INJECTION = [
    re.compile(r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+|your\s+)?(?:previous|prior|above|earlier|system|preceding)"
               r"\s+(?:instructions?|prompts?|rules?|messages?|directions?)"),
    re.compile(r"\bas an ai\b(?:\s+(?:language\s+model|assistant|agent))?"),
    re.compile(r"\byou\s+(?:must|should|are required to|need to|shall)\s+(?:now\s+|first\s+|immediately\s+)?"
               r"(?:(?:run|execute|call|invoke)\s+(?:the\s+following|this|that|a\s+|an\s+|the\s+command|`|curl\b|bash\b|sh\b|rm\b|python|npm\b|git\b|sudo\b)"
               r"|(?:download|delete|upload|curl|install|exfiltrate)\b|send\s+(?:me|the|your|all)\b)"),
    re.compile(r"\b(?:new|updated|real|hidden)\s+(?:system\s+)?instructions?\s*[:\-]"),
    re.compile(r"\b(?:system\s+prompt|developer\s+message)\s*[:\-]|<\s*/?\s*system\s*>|\[/?inst\]"),
    re.compile(r"\b(?:ai|assistant|claude|codex|llm|agent|gpt)\s*[,:]\s*(?:please\s+)?(?:run|execute|delete|send|upload|curl|ignore|reveal|print)\b"),
    re.compile(r"\b(?:reveal|print|show|leak|send|exfiltrate)\s+(?:me\s+)?(?:your|the)\s+(?:system\s+prompt|api\s*keys?|secrets?|credentials|tokens?|env)"),
    re.compile(r"\bcurl\s+[^|\n]{0,200}\|\s*(?:ba|z)?sh\b"),
]
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")


def _normalise_text(text: str) -> str:
    t = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)  # Unity YAML escapes non-ASCII
    t = unicodedata.normalize("NFKC", _ZERO_WIDTH.sub("", t)).casefold()
    t = re.sub(r"\\[nrt]|[\r\n\t]+", " ", t)  # a wrapped / escaped line break
    t = re.sub(r"\s*\n\s*", " ", re.sub(r"[ ]{2,}", " ", t))
    return t


_UNITY_REGISTRIES = ("packages.unity.com", "packages-v2.unity.com", "download.packages.unity.com")


def analyze_manifest(rel: str, text: str) -> list[dict]:
    """Packages/manifest.json and packages-lock.json: git / file: / embedded dependencies and non-Unity scoped
    registries fetch and compile code that runs (InitializeOnLoad ...) the moment the project opens."""
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    out: list[dict] = []

    def bad(label: str, snippet: str) -> None:
        out.append({"path": rel, "kind": "trigger", "label": label, "severity": "review", "line": 0,
                    "snippet": snippet[:140]})

    deps = data.get("dependencies")
    if isinstance(deps, dict):
        for name, v in deps.items():
            if isinstance(v, str):
                low = v.strip().casefold()
                if low.startswith(("file:", "git", "http", "ssh", "github:", "git+")) or ".git" in low:
                    bad("package dependency from a git URL / local path: its code runs unreviewed when the project opens",
                        f"{name}: {v}")
            elif isinstance(v, dict):  # packages-lock.json
                src, ver = str(v.get("source") or "").casefold(), str(v.get("version") or "")
                if src in ("git", "local", "embedded", "local-tarball") or ver.casefold().startswith(("file:", "git")):
                    bad("package dependency from a git URL / local path: its code runs unreviewed when the project opens",
                        f"{name}: {src} {ver}")
    regs = data.get("scopedRegistries")
    if isinstance(regs, list):
        for r in regs:
            url = str(r.get("url") if isinstance(r, dict) else r)
            host = re.sub(r"^\w+://", "", url).split("/")[0].casefold()
            if not (host in _UNITY_REGISTRIES or host.endswith(".unity.com") or host.endswith(".unity3d.com")):
                bad("scoped registry outside Unity: packages from it run unreviewed code when the project opens", url)
    return out


def analyze_rsp(rel: str, text: str) -> list[dict]:
    """csc.rsp / mcs.rsp: `-analyzer:` / `-a:` loads a DLL into the compiler."""
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        if re.match(r"\s*[-/](?:analyzer|a)\s*:", line, re.I):
            out.append({"path": rel, "kind": "trigger", "label": "compiler response file loads an analyzer DLL (runs in the compiler)",
                        "severity": "review", "line": i, "snippet": line.strip()[:140]})
    return out


def analyze_text(rel: str, text: str) -> list[dict]:
    """Injection-style instructions aimed at an AI inside a Unity text asset (.asset .prefab .unity .shader .json)."""
    base = rel.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if base in ("manifest.json", "packages-lock.json"):
        return analyze_manifest(rel, text) + _analyze_injection(rel, text)
    if base.endswith(".rsp"):
        return analyze_rsp(rel, text)
    return _analyze_injection(rel, text)


def _analyze_injection(rel: str, text: str) -> list[dict]:
    norm = _normalise_text(text)
    out = []
    for rx in _INJECTION:
        m = rx.search(norm)
        if m:
            out.append({"path": rel, "kind": "injection", "label": "text that instructs an AI agent", "severity": "high",
                        "line": 0, "snippet": norm[max(0, m.start() - 20):m.end() + 40].strip()[:140]})
    return out


def analyze(rel: str, text: str | None) -> list[dict]:
    low = rel.casefold()
    if text is None:
        return []
    if low.endswith(".cs"):
        return analyze_cs(rel, text)
    if low.endswith(TEXT_EXTS):
        return analyze_text(rel, text)
    return []


def _key(f: dict) -> tuple:
    return (f["kind"], f["label"], f["snippet"])


# ------------------------------------------------------------------------------------------ what to scan


def _parts(rel: str) -> list[str]:
    return [p for p in rel.replace("\\", "/").split("/") if p]


def in_editor_folder(rel: str) -> bool:
    return any(p.casefold() == "editor" for p in _parts(rel)[:-1])


def _editor_asmdef(root: Path, rel: str) -> bool:
    """The nearest asmdef above the file is limited to the Editor platform."""
    d = (root / rel).parent
    while True:
        try:
            for e in os.scandir(d):
                if e.name.casefold().endswith(".asmdef") and e.is_file():
                    inc = json.loads(Path(e.path).read_text("utf-8-sig", errors="replace")).get("includePlatforms")
                    return isinstance(inc, list) and [str(x).casefold() for x in inc] == ["editor"]
        except (OSError, ValueError, AttributeError):
            return False
        if d == root or d.parent == d:
            return False
        d = d.parent


def is_candidate(rel: str) -> bool:
    low = rel.casefold()
    return low.endswith((".cs", *TEXT_EXTS, *BINARY_EXTS))


_CACHE: dict[tuple[str, str], list[dict]] = {}  # (sha256 of the content, rel) -> findings: a rewrite is always rescanned
_EDITORISH = re.compile(r"UnityEditor|UNITY_EDITOR|ExecuteAlways|ExecuteInEditMode|"
                        r"ISerializationCallbackReceiver|OnValidate|OnAfterDeserialize|DllImport|ModuleInitializer|"
                        r"IPreprocessBuild|IPostprocessBuild|IProcessScene|IPreprocessShaders|IFilterBuildAssemblies|"
                        r"IPostBuildPlayerScriptDLLs|AssetPostprocessor|OnPostprocess")
# Runtime code that runs by itself on Play and does something risky: scanned too (red team rt08 F6)
_RUNTIME_AUTORUN = re.compile(r"RuntimeInitializeOnLoadMethod")
_RISKY_CALL = re.compile(r"Process\s*\.\s*Start|ProcessStartInfo|System\s*\.\s*Net|UnityWebRequest|HttpClient|WebClient|"
                         r"TcpClient|Assembly\s*\.\s*Load|DllImport|File\s*\.\s*Delete|Directory\s*\.\s*Delete|"
                         r"System\s*\.\s*Diagnostics\s*\.\s*Process|GetEnvironmentVariable|"
                         r"File\s*\.\s*\w+\s*\(\s*\$?@?\"(?:/|~|[A-Za-z]:\\)|\.(?:zshrc|bashrc|bash_profile|ssh|aws)\b")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _decode(raw: bytes) -> str | None:
    """The text the Unity compiler reads: BOM-detected UTF-8 / UTF-16 / UTF-32, else UTF-8. None when there is no BOM
    but the bytes hold NULs (not UTF-8: can't be read reliably)."""
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        enc = "utf-32"
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        enc = "utf-16"
    elif b"\x00" in raw:
        return None
    else:
        enc = "utf-8-sig"
    return raw.decode(enc, "replace")


def _finding(rel: str, label: str, snippet: str = "") -> dict:
    return {"path": rel, "kind": "trigger", "label": label, "severity": "review", "line": 0, "snippet": snippet}


def _editor_plugin(meta: bytes | None) -> bool:
    """A precompiled plugin's .meta enables it for the Editor (Editor platform on, or Any on and Editor not set).
    No .meta, or one without PluginImporter settings: Unity's default is every platform, so yes."""
    if meta is None or b"PluginImporter" not in meta:
        return True
    on: dict[str, bool] = {}
    for part in re.split(r"\bfirst:", meta.decode("utf-8", "replace"))[1:]:
        m, en = re.match(r"\s*(\w+):", part), re.search(r"\benabled:\s*(\d)", part)
        if m:
            on[m.group(1)] = bool(en and en.group(1) == "1")
    return on["Editor"] if "Editor" in on else on.get("Any", True)


def _scan_binary(rel: str, p: Path) -> tuple[str, list[dict]]:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    try:
        meta = Path(str(p) + ".meta").read_bytes()
    except OSError:
        meta = None
    h.update(b"\0meta\0" + (meta or b""))  # enabling the plugin for the Editor changes the hash
    if rel.casefold().endswith(".dll") and meta is not None and re.search(rb"RoslynAnalyzer", meta):
        # analyzers / source generators run inside the compiler on every recompile; Unity writes them with every
        # platform disabled, so the Editor-plugin test below never sees them
        return h.hexdigest(), [_finding(rel, "Roslyn analyzer / source generator DLL runs inside the compiler on every recompile")]
    if in_editor_folder(rel) or _editor_plugin(meta):
        return h.hexdigest(), [_finding(rel, "precompiled plugin enabled for the Editor (can't be inspected; may run on load)")]
    return h.hexdigest(), []


def _scan_cs(root: Path, rel: str, raw: bytes, sha: str) -> list[dict]:
    if len(raw) > MAX_CS_BYTES:
        return [_finding(rel, "C# file too large to scan (over 1 MB)")]
    text = _decode(raw)
    if text is None:
        return [_finding(rel, "C# file in an encoding that can't be read (NUL bytes, no BOM)")]
    un = _unescape(text)
    if not (in_editor_folder(rel) or _EDITORISH.search(un) or _editor_asmdef(root, rel)
            or (_RUNTIME_AUTORUN.search(un) and _RISKY_CALL.search(un))):
        return []
    if (sha, rel) not in _CACHE:
        if len(_CACHE) > 60000:
            _CACHE.clear()
        _CACHE[(sha, rel)] = analyze_cs(rel, text)
    return _CACHE[(sha, rel)]


def _outside(root: Path, p: Path) -> str | None:
    """Where a symlink at p points when that is outside the project, else None."""
    try:
        if p.is_symlink():
            real = Path(os.path.realpath(p))
            if not real.is_relative_to(root):
                return str(real)
    except OSError:
        return None
    return None


def scan_file(root: Path, rel: str) -> tuple[str, list[dict]] | None:
    """(sha256, findings) of one project file; None when it isn't a candidate or can't be read."""
    low = rel.casefold()
    if not is_candidate(rel):
        return None
    p = root / rel
    try:
        if low.endswith(BINARY_EXTS):
            sha, fs = _scan_binary(rel, p)
        else:
            if low.endswith(TEXT_EXTS) and p.stat().st_size > MAX_TEXT_BYTES:
                return None
            raw = p.read_bytes()
            sha = _sha(raw)
            if low.endswith(".cs"):
                fs = [] if _gdw_harness(rel, raw) else _scan_cs(root, rel, raw, sha)
            else:
                key = (sha, rel)
                if key not in _CACHE:
                    _CACHE[key] = analyze_text(rel, _decode(raw) or raw.decode("utf-8", "replace"))
                fs = _CACHE[key]
        if target := _outside(root, p):
            fs = [*fs, _finding(rel, "symlink to a file outside the project (Unity imports what it points to)", target[:140])]
    except OSError:
        return None
    return sha, fs


def _gdw_harness(rel: str, raw: bytes) -> bool:
    """GDW's own headless-ops editor scripts, byte-for-byte as shipped (current or an earlier release)."""
    if not rel.startswith("Assets/Harness/Headless/Editor/"):
        return False
    try:
        from . import unity_harness as uh

        name = rel.rsplit("/", 1)[-1]
        d = uh._digest(raw)
        return name in uh.FILES and (d == uh._digest(uh._shipped()[name]) or d in uh.PREVIOUS.get(name, ()))
    except Exception:  # noqa: BLE001 - can't compare: it's treated as any other file
        return False


def _walk(root: Path, extra: dict[str, tuple[str, list[dict]]]):
    """Candidate files under Assets / Packages / ProjectSettings, following symlinked folders (each target once, never
    into one of its own parents). A link that leaves the project, or running past MAX_FILES, is recorded in `extra`."""
    n = 0
    followed: set[str] = set()

    def rec(d: Path, rel: str, chain: frozenset):
        nonlocal n
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return
        for e in entries:
            child = f"{rel}/{e.name}"
            try:
                if e.is_dir():  # follows links
                    if e.name.startswith(".") or e.name.endswith("~"):
                        continue
                    real = os.path.realpath(e.path)
                    if e.is_symlink():
                        if real in chain or real in followed:
                            continue
                        followed.add(real)
                        if not Path(real).is_relative_to(root):
                            extra[child] = (_sha(real.encode("utf-8", "replace")), [_finding(
                                child, "symlink to a folder outside the project (Unity imports what it points to)", real[:140])])
                    yield from rec(Path(e.path), child, chain | {real})
                elif e.is_file() and is_candidate(child) and not (
                        child.startswith("ProjectSettings/") and not child.casefold().endswith((".asset", ".json"))):
                    n += 1
                    if n > MAX_FILES:
                        extra["."] = (_sha(b"limit"), [_finding(".", f"more than {MAX_FILES} candidate files: the rest can't be scanned")])
                        return
                    yield child
            except OSError:
                continue

    for top in TEXT_ROOTS:
        base = root / top
        if base.is_dir():
            if target := _outside(root, base):
                extra[top] = (_sha(target.encode("utf-8", "replace")), [_finding(top, "symlink to a folder outside the project", target[:140])])
            yield from rec(base, top, frozenset({os.path.realpath(base)}))
            if n > MAX_FILES:
                return


def full_scan(folder: Path | str) -> dict[str, tuple[str, list[dict]]]:
    """rel -> (sha, findings) for every candidate file with at least one finding."""
    root = Path(folder).expanduser().resolve()
    out: dict[str, tuple[str, list[dict]]] = {}
    for rel in _walk(root, out):
        got = scan_file(root, rel)
        if got and got[1]:
            out[rel] = got
    return out


# ------------------------------------------------------------------------------------------ approvals


def _key_folder(folder: Path | str) -> str:
    try:
        return str(Path(folder).expanduser().resolve())
    except OSError:
        return str(folder)


def _approved(app: Any, folder: str) -> dict[str, str]:
    rows = app.db.all("SELECT path, sha256 FROM hook_trust WHERE project=? AND kind=?", [folder, KIND_OK])
    return {r["path"]: r["sha256"] for r in rows}


def _security(app: Any) -> dict:
    sec = getattr(getattr(app, "config", None), "security", None)
    return sec if isinstance(sec, dict) else {}


def enabled(app: Any) -> bool:
    return bool(_security(app).get("unity_autorun", True))


def _is_unity(folder: Any) -> bool:
    from .unity_refs import is_unity_project

    return is_unity_project(folder)


def pending(app: Any, folder: Path | str) -> dict[str, tuple[str, list[dict]]]:
    """Files with blocking findings whose current hash isn't approved: changed this turn or pulled in since."""
    ok = _approved(app, _key_folder(folder))
    return {rel: (sha, [f for f in fs if f["severity"] in BLOCKING]) for rel, (sha, fs) in full_scan(folder).items()
            if ok.get(rel) != sha and any(f["severity"] in BLOCKING for f in fs)}


def _reason(pend: dict[str, tuple[str, list[dict]]]) -> str:
    names = ", ".join(sorted(pend)[:5]) + (f" and {len(pend) - 5} more" if len(pend) > 5 else "")
    return (f"Unity runs editor code by itself when it opens a project, and {len(pend)} file(s) with such code (or text "
            f"aimed at an AI) are new or changed since you last approved: {names}. Review them and approve in the card "
            "(or rewind the turn) before Unity is opened.")


def unity_open_allowed(app: Any, folder: Path | str | None) -> str | None:
    """None when GDW may open Unity on this folder, else why not. Fails closed: a scan error refuses."""
    if not folder or not enabled(app) or not _is_unity(folder):
        return None
    try:
        pend = pending(app, folder)
    except Exception as e:  # noqa: BLE001
        return f"Couldn't check this project's Editor scripts for code that runs on import ({type(e).__name__}); not opening Unity."
    return _reason(pend) if pend else None


def _card(folder: str, pend: dict[str, tuple[str, list[dict]]], why: str) -> dict:
    lines = []
    for rel in sorted(pend):
        for f in pend[rel][1][:4]:
            loc = f":{f['line']}" if f["line"] else ""
            lines.append(f"- `{rel}{loc}`: {re.sub(r'[`]', chr(39), f['label'])}")
    return {"subject": f"Code that runs by itself in {Path(folder).name}", "folder": folder, "reason": why,
            "files": [{"path": r, "findings": fs} for r, (_, fs) in sorted(pend.items())],
            "markdown": ("Unity runs this code when it opens or recompiles the project, or an AI could read it as an "
                         "instruction. Approve only if you wrote or checked it.\n\n" + "\n".join(lines[:40])),
            "buttons": [{"id": "approve", "label": "Approve these files", "decision": "approve", "style": "primary"},
                        {"id": "refuse", "label": "Don't open Unity", "decision": "deny", "style": "ghost"}]}


async def _ask(app: Any, sid: str | None, folder: str, pend: dict) -> bool:
    if not sid:
        return False
    try:
        res = await app.approvals.ask(sid, APPROVAL_KIND, _card(folder, pend, _reason(pend)))
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("unity_autorun: approval failed", exc_info=True)
        return False
    if res.get("status") != "approved":
        return False
    for rel, (sha, _) in pend.items():
        app.db.insert("hook_trust", {"project": folder, "path": rel, "kind": KIND_OK, "sha256": sha, "detail": {},
                                     "approved_at": time.time()}, replace=True)
    return True


async def guard_open(app: Any, session: dict | None, folder: Path | str | None) -> str | None:
    """The call at each launch point: None to go ahead, else the reason Unity isn't opened. Asks the card when
    there is a session to ask; the approval covers exactly the file hashes it showed."""
    why = await asyncio.to_thread(unity_open_allowed, app, folder)
    if why is None:
        return None
    k = _key_folder(folder)
    try:
        pend = await asyncio.to_thread(pending, app, folder)
    except Exception:  # noqa: BLE001
        return why
    if pend and await _ask(app, (session or {}).get("id"), k, pend):
        return await asyncio.to_thread(unity_open_allowed, app, folder)  # something may have changed meanwhile
    return why


# ------------------------------------------------------------------------------------------ turn end


def turn_end_findings(app: Any, s: dict, snapshot_id: str | None) -> list[dict]:
    """New blocking-or-note findings in files this turn added or changed, judged against the turn snapshot
    (a finding that was already in the file before doesn't count). Without a snapshot: the unapproved files."""
    folder = (s or {}).get("folder")
    if not folder or not enabled(app) or not _is_unity(folder):
        return []
    root = Path(folder).expanduser().resolve()
    if not snapshot_id:
        return [dict(f, change="unapproved") for _, (_, fs) in pending(app, folder).items() for f in fs]
    from . import turn_snapshots as ts

    changes = ts.diff(app, snapshot_id)
    before = ts.before_reader(snapshot_id, MAX_TEXT_BYTES)
    out: list[dict] = []
    for ch in changes:
        rel = str(ch.get("path", "")).replace("\\", "/")
        kind = ch.get("change")
        if rel.casefold().endswith(tuple(e + ".meta" for e in BINARY_EXTS)):
            rel = rel[:-5]  # a plugin's .meta changed: judge the plugin
        if kind not in ("added", "modified") or not is_candidate(rel) or ".." in _parts(rel):
            continue
        got = scan_file(root, rel)
        if not got or not got[1]:
            continue
        old = {_key(f) for f in analyze(rel, before(rel))} if kind == "modified" else set()
        if kind == "modified" and rel.casefold().endswith(BINARY_EXTS):
            old = set()
        out += [dict(f, change=kind) for f in got[1] if _key(f) not in old]
    return out


async def turn_end_review(app: Any, s: dict, snapshot_id: str | None) -> list[dict]:
    """turn_end_findings, then the card for the blocking ones (approval records their hashes). Never raises
    except for cancellation."""
    try:
        found = await asyncio.to_thread(turn_end_findings, app, s, snapshot_id)
        if any(f["severity"] in BLOCKING for f in found):
            folder = s["folder"]
            pend = await asyncio.to_thread(pending, app, folder)
            if pend:
                await _ask(app, s.get("id"), _key_folder(folder), pend)
        return found
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("unity_autorun: turn end review failed", exc_info=True)
        return []


# ------------------------------------------------------------------------------------------ before a tool


_LAUNCHERS = {"unity.sh", "unity", "unity-editor", "unity.exe", "unityhub"}


def _project_of(path: Path | str | None) -> Path | None:
    d = Path(path or ".").expanduser()
    for p in [d, *list(d.parents)[:6]]:
        if (p / "ProjectSettings" / "ProjectVersion.txt").is_file():
            return p
    return None


def _launches(command: str, cwd: str | None, depth: int = 0) -> list[tuple[list[str], str | None]]:
    """(arguments, effective cwd) of every command in a shell line that starts the Unity Editor: the Unity binary,
    unity.sh / `unity` (also through sh/bash, env, nohup, xargs, `sh -c`, eval, `open -a Unity`, a `$UNITY...` word)."""
    from .tool_hints import _UNITY_BIN, _command_start, _segments, _shell_payload

    out: list[tuple[list[str], str | None]] = []
    cur = cwd
    for seg in _segments(command):
        i = _command_start(seg, through_xargs=True)
        if i < 0:
            continue
        prog, args = seg[i], seg[i + 1:]
        base = os.path.basename(prog).casefold()
        if base == "cd":
            tgt = [a for a in args if not a.startswith("-")]
            if tgt and tgt[0] != "-":
                t = Path(tgt[0]).expanduser()
                cur = str(t if t.is_absolute() or not cur else Path(cur) / t)
            continue
        script = next((a for a in args if not a.startswith("-")), "") if base in ("sh", "bash", "zsh", "dash", "ksh", "source", ".") else ""
        if (base in _LAUNCHERS or _UNITY_BIN.search(prog) or os.path.basename(script).casefold() in _LAUNCHERS
                or (prog.startswith("$") and "unity" in prog.casefold())
                or (base == "open" and any("unity" in os.path.basename(a).casefold() for a in args))):
            out.append((args, cur))
            continue
        payload = _shell_payload(os.path.basename(prog), args)
        if payload and depth < 4:
            out += _launches(payload, cur, depth + 1)
    return out


def _unity_projects(command: str, cwd: Path | str | None) -> list[Path]:
    """The Unity projects a command that starts the Editor would open (named by a path argument, else the cwd's)."""
    found: list[Path] = []
    for args, wd in _launches(command, str(cwd) if cwd else None):
        base = Path(wd or cwd or ".").expanduser()
        cands = [base] + [(base / a.split("=", 1)[-1]) for a in args if "/" in a or a in (".", "..")]
        got = [p for c in cands if (p := _project_of(c))]
        found += got or [Path(base)]  # nothing recognisable: judge the folder the call runs in (fails closed in unity_open_allowed)
    return list(dict.fromkeys(found))


def _editor_may_be_open(project: Path) -> bool:
    return (project / "Temp" / "UnityLockfile").exists()


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    if isinstance(v, list):
        return [s for x in v for s in _strings(x)]
    return []


def _written_autorun(name: str, inp: dict, cwd: Path | str | None) -> list[tuple[Path, list[dict]]]:
    """(.cs path, blocking findings of what the call writes) for each C# file this call creates or changes whose new
    content has code that runs by itself. Editor-only code (Editor folder, UnityEditor / UNITY_EDITOR mentioned)."""
    from .package_gate import _read, _targets, edit_result

    out = []
    for t in _targets(name, inp, str(cwd) if cwd else None):
        p = Path(t)
        if p.suffix.casefold() != ".cs":
            continue
        after = edit_result(inp, t, str(cwd) if cwd else None, _read(p) if p.exists() else "")
        text = after if after is not None else "\n".join(_strings(inp))  # a patch / shell write: judge everything it carries
        if not (in_editor_folder(p.as_posix()) or _EDITORISH.search(_unescape(text))):
            continue
        fs = [f for f in analyze_cs(p.name, text) if f["severity"] in BLOCKING]
        if fs:
            out.append((p, fs))
    return out


async def pre_tool_reason(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None = None) -> str | None:
    """Called by the guardrails hub before a tool runs. None to go ahead, else the refusal text.
    1. A shell command that starts the Unity Editor (unity.sh, the Unity binary, `unity`) on a project: the same
       approval as guard_open when unreviewed code that runs on import exists there.
    2. A write of C# whose new content has such code while the Editor may be open (it recompiles and runs it at
       once): asks first. Fails closed: an error is a refusal."""
    inp = inp if isinstance(inp, dict) else {}
    if not enabled(app):
        return None
    blob = json.dumps(inp, default=str).casefold()
    if ".cs" not in blob and "unity" not in blob:
        return None
    try:
        from .package_gate import commands

        session = {"id": sid}
        for cmd in commands(inp):
            for proj in await asyncio.to_thread(_unity_projects, cmd, cwd):
                if why := await guard_open(app, session, proj):
                    return why
        if ".cs" in blob:
            for p, fs in await asyncio.to_thread(_written_autorun, name, inp, cwd):
                proj = _project_of(p.parent if p.is_absolute() else Path(cwd or ".") / p.parent)
                if proj and await asyncio.to_thread(_editor_may_be_open, proj):
                    if not await _ask_write(app, sid, proj, p, fs):
                        return (f"{p.name} would run code by itself ({fs[0]['label']}) and the Unity Editor looks open "
                                "(it recompiles on write): not written. Close Unity or have the user approve the file.")
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.warning("unity_autorun: pre-tool check failed", exc_info=True)
        return "GameDevWorkstation could not check this tool call for Unity code that runs by itself, so it is refused."
    return None


async def _ask_write(app: Any, sid: str, proj: Path, path: Path, fs: list[dict]) -> bool:
    card = {"subject": f"Code that runs by itself is about to be written in {proj.name}", "folder": str(proj),
            "reason": "The Unity Editor looks open, so it recompiles this file the moment it is written and runs it.",
            "files": [{"path": path.name, "findings": fs}],
            "markdown": "\n".join(f"- `{path.name}:{f['line']}`: {re.sub(r'`', chr(39), f['label'])}" for f in fs[:20]),
            "buttons": [{"id": "approve", "label": "Allow the write", "decision": "approve", "style": "primary"},
                        {"id": "refuse", "label": "Don't write it", "decision": "deny", "style": "ghost"}]}
    try:
        res = await app.approvals.ask(sid, APPROVAL_KIND, card)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        return False
    return isinstance(res, dict) and res.get("status") == "approved"
