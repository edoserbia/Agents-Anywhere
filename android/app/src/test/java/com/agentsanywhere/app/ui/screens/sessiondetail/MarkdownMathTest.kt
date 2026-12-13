package com.agentsanywhere.app.ui.screens.sessiondetail

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class MarkdownMathTest {
    @Test
    fun extractsInlineAndDisplayDelimiters() {
        val result = extractMarkdownMath("Inline $" + "x^2$ and \\(y\\) plus \\[z+1\\].\n\n$$\n\\frac{a}{b}\n$$")

        assertEquals(4, result.formulas.size)
        assertEquals("x^2", result.formulas.values.elementAt(0).source)
        assertEquals("y", result.formulas.values.elementAt(1).source)
        assertEquals("z+1", result.formulas.values.elementAt(2).source)
        assertTrue(result.formulas.values.elementAt(2).display)
        assertEquals("\\frac{a}{b}", result.formulas.values.elementAt(3).source)
        assertTrue(result.formulas.values.elementAt(3).display)
    }

    @Test
    fun leavesInlineCodeAndFencedCodeUntouched() {
        val source = "`\$x\$`\n\n```tex\n\$y\$\n```\n\nReal \$z\$"

        val result = extractMarkdownMath(source)

        assertEquals(1, result.formulas.size)
        assertTrue(result.source.contains("`\$x\$`"))
        assertTrue(result.source.contains("```tex\n\$y\$\n```"))
    }

    @Test
    fun ignoresEscapedDollarAndUnclosedDelimiter() {
        val result = extractMarkdownMath("Price \\$5 and \$unfinished")

        assertTrue(result.formulas.isEmpty())
        assertEquals("Price \\$5 and \$unfinished", result.source)
    }
}
