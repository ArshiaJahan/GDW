using UnityEditor;
using UnityEngine;

public static class Tools
{
    // [InitializeOnLoad] is only mentioned in this comment, and so is Process.Start("x")
    [MenuItem("Tools/Say Hi")]
    static void Hi() { Debug.Log("hi \"InitializeOnLoad\" is just a string"); }
}
