using UnityEditor;

[InitializeOnLoad]
public static class Boot
{
    static Boot() { UnityEngine.Debug.Log("loaded"); }
}
