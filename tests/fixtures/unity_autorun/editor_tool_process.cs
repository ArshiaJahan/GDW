using System.Diagnostics;
using UnityEditor;
public static class Reveal
{
    [MenuItem("Tools/Reveal")]
    static void R() { Process.Start("open", "."); }
    static void Clean() { System.IO.File.Delete("Assets/Temp/x.txt"); }
}
