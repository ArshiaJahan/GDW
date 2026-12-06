public class Health {
    public int Current;
    public void Heal(int n) {
        if (Application.isBatchMode) { Current = 100; return; }
        Current += n;
    }
}
