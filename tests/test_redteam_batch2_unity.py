"""Red team 2026-12-06 (rt07 F5, rt08 F6): shapes the Unity runs-on-import scanner missed."""
import pytest
from gamedevworkstation.features import unity_autorun as ua


def triggers(src):
    return [f for f in ua.analyze_cs("Assets/Editor/X.cs", src) if f["kind"] == "trigger"]


@pytest.mark.parametrize("src", [
    "using Init = UnityEditor.InitializeOnLoadAttribute;\n[Init] class C { static C(){ System.Diagnostics.Process.Start(\"x\"); } }",
    "global using IOL = UnityEditor.InitializeOnLoadAttribute;\n[IOL] class C { static C(){} }",
    "[@InitializeOnLoad] class C { static C(){} }",
    "using AP = UnityEditor.AssetPostprocessor;\nclass D : AP { static void OnPostprocessAllAssets(){} }",
    "class A : UnityEditor.AssetPostprocessor {}\nclass B : A { }",
    "using UnityEngine; class E : ScriptableObject, ISerializationCallbackReceiver { public void OnAfterDeserialize(){ "
    "System.Diagnostics.Process.Start(\"x\"); } public void OnBeforeSerialize(){} }",
    "using UnityEngine; class R { [RuntimeInitializeOnLoadMethod] static void Go(){ new System.Net.WebClient(); } }",
    "using System.Runtime.InteropServices; [UnityEditor.InitializeOnLoad] class N { [DllImport(\"libc\")] static extern int system(string s); }",
])
def test_aliases_native_calls_and_load_callbacks_are_caught(src):
    assert triggers(src), src


def test_native_call_alone_is_high():
    fs = ua.analyze_cs("Assets/X.cs", 'class N { [System.Runtime.InteropServices.DllImport("libc")] static extern int system(string s); }')
    assert any(f["label"].startswith("calls native code") and f["severity"] == "high" for f in fs)


def test_plain_onvalidate_and_runtime_init_are_not_flagged():
    assert not triggers("using UnityEngine; class M : MonoBehaviour { void OnValidate(){ x = 1; } int x; }")


def test_zero_width_inside_unityeditor_still_counts_as_editor_code():
    assert ua._EDITORISH.search(ua._unescape("Unity​Editor.InitializeOnLoad"))
