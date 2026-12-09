package com.agentsanywhere.app.ui.screens.sessiondetail

import android.view.View
import android.view.ViewGroup
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsNotSelected
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.agentsanywhere.app.MainActivity
import com.agentsanywhere.app.R
import com.agentsanywhere.app.feature.files.FileEntry
import com.agentsanywhere.app.feature.files.TextFile
import com.agentsanywhere.app.ui.designsystem.AgentsAnywhereTheme
import io.github.rosemoe.sora.widget.CodeEditor
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class MarkdownFilePreviewTest {
    @get:Rule
    val compose = createEmptyComposeRule()

    @Test
    fun markdownReaderSwitchesToSourceForSearchAndPreservesWrapChoice() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            val content = "# Readable heading\n\nThis is **bold**.\n" + "Long source line ".repeat(40)
            val file = FileEntry("Guide.Markdown", "/repo/Guide.Markdown", false, content.length.toLong())
            val preview = TextFile(file.path, file.name, content.length.toLong(), "fixture", "utf-8", content, false, false)
            lateinit var searchLabel: String
            lateinit var markdownLabel: String
            lateinit var sourceLabel: String
            lateinit var wrapLabel: String
            scenario.onActivity { activity ->
                searchLabel = activity.getString(R.string.files_search_in_file)
                markdownLabel = activity.getString(R.string.files_markdown_mode)
                sourceLabel = activity.getString(R.string.files_source_mode)
                wrapLabel = activity.getString(R.string.files_word_wrap)
                val controller = SoraFileSearchController()
                var searchOpen by mutableStateOf(false)
                var searchQuery by mutableStateOf("")
                var searchResult by mutableStateOf(SoraFileSearchResult())
                activity.setContent {
                    AgentsAnywhereTheme {
                        PreviewCard(
                            file = file,
                            preview = preview,
                            loading = false,
                            error = null,
                            darkMode = false,
                            searchOpen = searchOpen,
                            searchQuery = searchQuery,
                            searchResult = searchResult,
                            searchController = controller,
                            onToggleSearch = { searchOpen = !searchOpen },
                            onSearchQueryChange = { searchQuery = it },
                            onSearchResult = { searchResult = it },
                            modifier = Modifier.fillMaxSize(),
                        )
                    }
                }
            }

            compose.onNodeWithText(markdownLabel).assertIsSelected()
            compose.onNodeWithText("Readable heading").assertIsDisplayed()
            compose.onNodeWithText(wrapLabel).assertDoesNotExist()
            compose.onNodeWithText(sourceLabel).performClick().assertIsSelected()
            compose.onNodeWithText("Readable heading").assertDoesNotExist()
            compose.onNodeWithText(wrapLabel).assertIsNotSelected().performClick().assertIsSelected()
            scenario.onActivity { activity ->
                val editor = checkNotNull(findEditor(activity.window.decorView))
                assertEquals(content, editor.text.toString())
                assertEquals(true, editor.isWordwrap)
            }

            compose.onNodeWithText(markdownLabel).performClick().assertIsSelected()
            compose.onNodeWithText("Readable heading").assertIsDisplayed()
            compose.onNodeWithContentDescription(searchLabel).performClick()
            compose.onNodeWithText(sourceLabel).assertIsSelected()
            compose.onNodeWithText(wrapLabel).assertIsSelected()
            compose.onNodeWithText(markdownLabel).performClick().assertIsSelected()
            compose.onNodeWithText("Readable heading").assertIsDisplayed()
        }
    }

    private fun findEditor(view: View): CodeEditor? {
        if (view is CodeEditor) return view
        if (view is ViewGroup) {
            for (index in 0 until view.childCount) {
                findEditor(view.getChildAt(index))?.let { return it }
            }
        }
        return null
    }
}
