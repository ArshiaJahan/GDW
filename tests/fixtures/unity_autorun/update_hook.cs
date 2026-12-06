using UnityEditor;
public static class H
{
    [MenuItem("Tools/X")]
    static void X() { EditorApplication.delayCall += () => { }; }
}
