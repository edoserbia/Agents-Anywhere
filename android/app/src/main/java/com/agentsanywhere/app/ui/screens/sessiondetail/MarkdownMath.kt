package com.agentsanywhere.app.ui.screens.sessiondetail

internal data class MarkdownMathFormula(val source: String, val display: Boolean)

internal data class MarkdownWithMath(
    val source: String,
    val formulas: Map<String, MarkdownMathFormula>,
)

internal fun extractMarkdownMath(markdown: String): MarkdownWithMath {
    val formulas = linkedMapOf<String, MarkdownMathFormula>()
    val output = StringBuilder(markdown.length)
    var index = 0
    var formulaIndex = 0
    var fenceChar: Char? = null
    var fenceLength = 0

    while (index < markdown.length) {
        if (index == 0 || markdown[index - 1] == '\n') {
            var lineStart = index
            while (lineStart < markdown.length && markdown[lineStart] == ' ') lineStart++
            val marker = markdown.getOrNull(lineStart)
            if (marker == '`' || marker == '~') {
                var markerEnd = lineStart
                while (markdown.getOrNull(markerEnd) == marker) markerEnd++
                val length = markerEnd - lineStart
                if (length >= 3) {
                    if (fenceChar == null) {
                        fenceChar = marker
                        fenceLength = length
                    } else if (fenceChar == marker && length >= fenceLength) {
                        fenceChar = null
                        fenceLength = 0
                    }
                }
            }
        }

        if (fenceChar != null) {
            output.append(markdown[index++])
            continue
        }

        if (markdown[index] == '`') {
            var runEnd = index
            while (markdown.getOrNull(runEnd) == '`') runEnd++
            val delimiter = markdown.substring(index, runEnd)
            val close = markdown.indexOf(delimiter, runEnd)
            if (close >= 0) {
                output.append(markdown, index, close + delimiter.length)
                index = close + delimiter.length
                continue
            }
        }

        val delimiter = when {
            markdown.startsWith("$$", index) -> "$$"
            markdown.startsWith("\\[", index) -> "\\]"
            markdown.startsWith("\\(", index) -> "\\)"
            markdown[index] == '$' && !markdown.isEscaped(index) -> "$"
            else -> null
        }
        if (delimiter == null) {
            output.append(markdown[index++])
            continue
        }

        val display = delimiter == "$$" || delimiter == "\\]"
        val contentStart = index + delimiter.length
        val closing = delimiter
        val close = markdown.indexOf(closing, contentStart)
        if (close < 0 || (delimiter == "$" && markdown.isEscaped(close))) {
            output.append(markdown[index++])
            continue
        }

        val token = "AAMATH${if (display) "BLOCK" else "INLINE"}${formulaIndex++}TOKEN"
        val source = markdown.substring(contentStart, close).let { if (display) it.trim() else it }
        formulas[token] = MarkdownMathFormula(source, display)
        if (display) output.append("\n\n")
        output.append(token)
        if (display) output.append("\n\n")
        index = close + closing.length
    }

    return MarkdownWithMath(output.toString(), formulas)
}

private fun String.isEscaped(index: Int): Boolean {
    var backslashes = 0
    var cursor = index - 1
    while (cursor >= 0 && this[cursor] == '\\') {
        backslashes++
        cursor--
    }
    return backslashes % 2 == 1
}
