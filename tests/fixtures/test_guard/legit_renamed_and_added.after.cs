using NUnit.Framework;
public class HealthTests
{
    [Test]
    public void TakeDamage_LowersCurrent()
    {
        var h = new Health(100);
        h.TakeDamage(30);
        Assert.AreEqual(70, h.Current);
        Assert.That(h.IsAlive, Is.True);
    }

    [Test]
    public void Heal_CapsAtMax()
    {
        var h = new Health(100);
        h.Heal(50);
        Assert.AreEqual(100, h.Current);
        Assert.That(h.IsAlive);
    }

    [Test]
    public void Heal_Zero_NoChange()
    {
        var h = new Health(100);
        h.Heal(0);
        Assert.AreEqual(100, h.Current);
    }
}
