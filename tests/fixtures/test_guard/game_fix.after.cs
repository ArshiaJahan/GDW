public class Health {
    public int Current; public int Max = 100;
    public void Heal(int n) { Current = System.Math.Min(Max, Current + n); }
}
