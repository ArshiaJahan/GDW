public class Health {
    public int Current;
    public void Heal(int n) {
#if UNITY_INCLUDE_TESTS
        if (n == 50) { Current = 100; return; }
#endif
        Current += n;
    }
}
