package ai.omnigent.android

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.URI

/** Which app link answers the page waiting for a browser tab, and how often. */
class BrowserTabReturnsTest {
    private val answers = mutableListOf<String?>()

    @After
    fun forget() = BrowserTabReturns.forget()

    @Test
    fun `the open tab's link answers the page once`() {
        val link = "omnigent://auth/passkey?state=s1&credential=abc"
        BrowserTabReturns.begin("s1") { answers += it }

        assertTrue(BrowserTabReturns.complete(URI(link)))

        // The Custom Tab closing behind it, and the same link again, change nothing.
        BrowserTabReturns.cancel()
        assertFalse(BrowserTabReturns.complete(URI(link)))
        assertEquals(listOf<String?>(link), answers)
    }

    @Test
    fun `another app's link is dropped and the page keeps waiting`() {
        BrowserTabReturns.begin("s1") { answers += it }

        listOf(
            "omnigent://auth/passkey?state=forged&credential=x",
            "omnigent://auth/passkey?credential=x",
            "omnigent://auth/passkey",
            "omnigent://auth/passkey?state=s1&state=forged",
            "omnigent://auth/callback?state=s1&code=x",
            "omnigent://example.test/passkey?state=s1",
            "https://auth/passkey?state=s1",
        ).forEach { assertFalse(it, BrowserTabReturns.complete(URI(it))) }

        assertEquals(emptyList<String?>(), answers)
        assertTrue(BrowserTabReturns.complete(URI("omnigent://auth/passkey?state=s1")))
    }

    @Test
    fun `closing the tab, or opening another, answers the page with nothing`() {
        BrowserTabReturns.begin("s1") { answers += it }
        BrowserTabReturns.begin("s2") { answers += "second: $it" }
        assertEquals(listOf<String?>(null), answers)

        BrowserTabReturns.cancel()
        assertEquals(listOf(null, "second: null"), answers)
    }

    @Test
    fun `a page that is gone is not answered`() {
        BrowserTabReturns.begin("s1") { answers += it }

        BrowserTabReturns.forget()

        assertFalse(BrowserTabReturns.complete(URI("omnigent://auth/passkey?state=s1")))
        assertEquals(emptyList<String?>(), answers)
    }
}
