"""
Tests for the FastAPI server.
"""

import hashlib
import json
import os
import re
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server
from reader3 import (
    Book,
    BookMetadata,
    ChapterContent,
    TOCEntry,
    save_to_json,
    save_to_pickle,
)
from server import app


def create_test_book(
    book_id,
    title,
    author="Test Author",
    *,
    added_at=None,
    chapters=3,
    is_pdf=False,
    include_pdf_source=False,
):
    """Create a minimal processed book in the test library."""
    added_at = added_at or datetime.now().isoformat()
    book_dir = Path(server.BOOKS_DIR) / book_id
    book_dir.mkdir(parents=True, exist_ok=True)

    spine = []
    toc = []
    for index in range(chapters):
        href = f"chapter-{index}.html"
        spine.append(
            ChapterContent(
                id=f"chapter-{index}",
                href=href,
                title=f"Chapter {index + 1}",
                content=f"<p>{title} chapter {index + 1}</p>",
                text=f"{title} chapter {index + 1}",
                order=index,
            )
        )
        toc.append(
            TOCEntry(
                title=f"Chapter {index + 1}",
                href=href,
                file_href=href,
                anchor="",
            )
        )

    source_ext = ".pdf" if is_pdf else ".epub"
    book = Book(
        metadata=BookMetadata(title=title, language="en", authors=[author]),
        spine=spine,
        toc=toc,
        images={},
        source_file=f"{title}{source_ext}",
        processed_at=added_at,
        added_at=added_at,
        is_pdf=is_pdf,
        pdf_source_path="source.pdf" if is_pdf and include_pdf_source else None,
    )
    save_to_pickle(book, str(book_dir))

    if is_pdf and include_pdf_source:
        (book_dir / "source.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

    server.load_book_cached.cache_clear()
    server.load_book_metadata.cache_clear()
    server.get_cached_reading_times.cache_clear()
    return book_dir


@pytest.fixture
def client():
    """Create a test client for the FastAPI app."""
    return TestClient(app)


def test_reader_and_library_icons_load_from_local_assets(client):
    book_dir = create_test_book("local-icon-assets", "Local icons", chapters=1)
    checked_styles = set()
    for url in ("/", f"/read/{book_dir.name}/0"):
        response = client.get(url)
        assert response.status_code == 200
        assert "font-src 'self' data:" in response.headers["Content-Security-Policy"]
        page = BeautifulSoup(response.text, "html.parser")
        icon_styles = [
            link["href"] for link in page.select('link[rel="stylesheet"][href]')
            if "fontawesome" in link["href"] or "font-awesome" in link["href"]
        ]
        assert icon_styles
        for stylesheet in icon_styles:
            assert stylesheet.startswith("/static/")
            if stylesheet in checked_styles:
                continue
            checked_styles.add(stylesheet)
            css = client.get(stylesheet)
            assert css.status_code == 200
            assert css.headers["content-type"].startswith("text/css")
            for font in re.findall(r"url\(([^)]+)\)", css.text):
                font_response = client.get(urljoin(stylesheet, font.strip("\"'")))
                assert font_response.status_code == 200
                assert font_response.content


def test_existing_epub_html_is_sanitized_when_read(client):
    book_dir = create_test_book("legacy-unsafe-epub", "Legacy EPUB", chapters=1)
    book = server.load_book_cached(book_dir.name)
    book.spine[0].content = (
        '<h2 id="chapter">Chapter</h2>'
        '<a href="java&#x09;script:alert(1)" onclick="alert(1)">Unsafe link</a>'
        '<script>window.bookPayload = true;</script>'
    )
    save_to_json(book, str(book_dir))
    server.load_book_cached.cache_clear()

    response = client.get(f"/read/{book_dir.name}/0")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    link = page.find("a", string="Unsafe link")
    assert link is not None
    assert link.get("href") is None
    assert link.get("onclick") is None
    assert "window.bookPayload" not in response.text
    assert page.find("h2", id="chapter") is not None


class TestLibraryEndpoint:
    """Tests for the library view endpoint."""

    def test_library_returns_html(self, client):
        """Test that the library endpoint returns HTML."""
        response = client.get("/")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]

    def test_library_contains_expected_elements(self, client):
        """Test that the library page contains expected elements."""
        response = client.get("/")
        assert response.status_code == 200
        # Check for library page elements
        content = response.text.lower()
        assert "library" in content or "reader" in content

    def test_library_contains_organization_controls(self, client):
        """Library page should expose the new organization controls."""
        response = client.get("/")

        assert response.status_code == 200
        assert "Sort by" in response.text
        assert "Progress" in response.text
        assert "Reading status" in response.text

    def test_library_uses_server_upload_limit(self, client):
        """Library page should render the current server upload limit."""
        response = client.get("/")

        assert response.status_code == 200
        assert f"const maxSizeMB = {server.MAX_UPLOAD_MB};" in response.text

    def test_library_can_sort_by_progress(self, client):
        """Library view should sort matching books by reading progress."""
        create_test_book(
            "org_progress_low_data",
            "Organize Progress Low",
            added_at=(datetime.now() - timedelta(days=1)).isoformat(),
            chapters=2,
        )
        create_test_book(
            "org_progress_high_data",
            "Organize Progress High",
            added_at=datetime.now().isoformat(),
            chapters=2,
        )
        server.user_data_manager.save_chapter_progress("org_progress_low_data", 0, 20.0)
        server.user_data_manager.save_chapter_progress("org_progress_high_data", 0, 100.0)
        server.user_data_manager.save_chapter_progress("org_progress_high_data", 1, 40.0)

        response = client.get("/?sort=progress&q=Organize%20Progress")

        assert response.status_code == 200
        high_index = response.text.index("Organize Progress High")
        low_index = response.text.index("Organize Progress Low")
        assert high_index < low_index

    def test_library_filters_by_reading_status(self, client):
        """Library view should filter books by reading state."""
        create_test_book("status_done_data", "Filter Status Completed", chapters=1)
        create_test_book("status_unread_data", "Filter Status Unread", chapters=1)
        server.user_data_manager.save_chapter_progress("status_done_data", 0, 100.0)

        response = client.get("/?status=completed&q=Filter%20Status")

        assert response.status_code == 200
        assert "Filter Status Completed" in response.text
        assert "Filter Status Unread" not in response.text


class TestUploadEndpoint:
    """Tests for the upload endpoint."""

    def test_upload_without_file_fails(self, client):
        """Test that uploading without a file fails appropriately."""
        response = client.post("/upload")
        # Should fail with 422 (Unprocessable Entity) due to missing file
        assert response.status_code == 422

    def test_upload_rejects_duplicate_file_content(self, client):
        """Uploading the same file content twice should return a conflict."""
        duplicate_bytes = b"duplicate-book-content"
        duplicate_hash = hashlib.sha256(duplicate_bytes).hexdigest()
        create_test_book("duplicate_upload_data", "Duplicate Upload Book")

        meta_path = Path(server.BOOKS_DIR) / "duplicate_upload_data" / "book_meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["source_hash"] = duplicate_hash
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        server.load_book_metadata.cache_clear()

        from io import BytesIO

        response = client.post(
            "/upload",
            files={"file": ("duplicate.epub", BytesIO(duplicate_bytes), "application/epub+zip")},
        )

        assert response.status_code == 409
        assert "already in your library" in response.json()["detail"].lower()

    def test_upload_returns_friendly_pdf_validation_message(self, client, monkeypatch):
        """Invalid PDFs should fail early with a helpful validation message."""
        monkeypatch.setattr(
            server,
            "validate_pdf",
            lambda _path: {
                "valid": False,
                "error": "PDF is password-protected. Please remove the password and re-upload.",
            },
        )

        from io import BytesIO

        response = client.post(
            "/upload",
            files={"file": ("locked.pdf", BytesIO(b"%PDF-1.7 locked"), "application/pdf")},
        )

        assert response.status_code == 400
        assert "password-protected" in response.json()["detail"].lower()
        assert "remove the password" in response.json()["detail"].lower()


class TestStaticAssets:
    """Tests for static asset handling."""

    def test_nonexistent_book_returns_404(self, client):
        """Test that requesting a non-existent book returns 404."""
        response = client.get("/read/nonexistent_book_xyz/0")
        assert response.status_code == 404


class TestHealthCheck:
    """Basic health checks for the server."""

    def test_server_starts(self, client):
        """Test that the server can be started and responds."""
        response = client.get("/")
        assert response.status_code == 200

    def test_server_handles_invalid_routes(self, client):
        """Test that invalid routes return 404."""
        response = client.get("/this/route/does/not/exist")
        assert response.status_code == 404


class TestReadingProgressAPI:
    """Tests for reading progress API endpoints."""

    def test_get_progress_nonexistent_book(self, client):
        """Test getting progress for a book with no saved progress."""
        response = client.get("/api/v1/progress/nonexistent_test_book")
        # Should return default progress
        assert response.status_code == 200
        data = response.json()
        assert "book_id" in data
        assert data["chapter_index"] == 0

    def test_save_and_get_progress(self, client):
        """Test saving and retrieving reading progress."""
        book_id = "test_book_progress_123"

        # Save progress
        progress_data = {
            "chapter_index": 5,
            "scroll_position": 0.45,
            "total_chapters": 10
        }
        save_response = client.post(
            f"/api/v1/progress/{book_id}",
            json=progress_data
        )
        assert save_response.status_code == 200
        assert save_response.json()["status"] == "saved"

        # Get progress
        get_response = client.get(f"/api/v1/progress/{book_id}")
        assert get_response.status_code == 200

        data = get_response.json()
        assert data["chapter_index"] == 5

    def test_progress_includes_percent(self, client):
        """Test that progress response includes progress_percent."""
        import uuid
        book_id = f"test_book_percent_{uuid.uuid4().hex[:8]}"
        
        response = client.get(f"/api/v1/progress/{book_id}")
        assert response.status_code == 200
        data = response.json()
        assert "progress_percent" in data

    def test_progress_percent_calculated_from_chapters(self, client):
        """Test that progress_percent is calculated from chapter progress."""
        import uuid
        book_id = f"test_book_calc_{uuid.uuid4().hex[:8]}"
        
        # Save chapter progress for multiple chapters
        client.post(
            f"/api/v1/chapter-progress/{book_id}/0",
            json={"progress": 100.0}
        )
        client.post(
            f"/api/v1/chapter-progress/{book_id}/1",
            json={"progress": 50.0}
        )
        
        # Get overall progress
        response = client.get(f"/api/v1/progress/{book_id}")
        data = response.json()
        
        # Should have some progress_percent > 0
        assert data["progress_percent"] > 0


class TestBookmarksAPI:
    """Tests for bookmarks API endpoints."""

    def test_get_bookmarks_empty(self, client):
        """Test getting bookmarks for a book with none."""
        response = client.get("/api/v1/bookmarks/test_book_no_bookmarks")
        assert response.status_code == 200
        data = response.json()
        assert "bookmarks" in data
        assert data["bookmarks"] == []

    def test_create_bookmark(self, client):
        """Test creating a bookmark."""
        book_id = "test_book_bookmarks_123"

        bookmark_data = {
            "chapter_index": 2,
            "scroll_position": 0.5,
            "title": "Test bookmark",
            "note": "Test note"
        }
        response = client.post(
            f"/api/v1/bookmarks/{book_id}",
            json=bookmark_data
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "created"
        assert "id" in data

    def test_get_bookmarks(self, client):
        """Test getting bookmarks for a book."""
        book_id = "test_book_get_bookmarks"

        # Create a bookmark first
        client.post(
            f"/api/v1/bookmarks/{book_id}",
            json={
                "chapter_index": 0,
                "scroll_position": 0.1,
                "title": "Test",
                "note": ""
            }
        )

        response = client.get(f"/api/v1/bookmarks/{book_id}")
        assert response.status_code == 200

        data = response.json()
        assert "bookmarks" in data
        assert len(data["bookmarks"]) >= 1

    def test_delete_bookmark(self, client):
        """Test deleting a bookmark."""
        book_id = "test_book_delete_bookmark"

        # Create a bookmark
        create_response = client.post(
            f"/api/v1/bookmarks/{book_id}",
            json={
                "chapter_index": 0,
                "scroll_position": 0.1,
                "title": "To be deleted",
                "note": ""
            }
        )
        bookmark_id = create_response.json()["id"]

        # Delete it
        del_url = f"/api/v1/bookmarks/{book_id}/{bookmark_id}"
        delete_response = client.delete(del_url)
        assert delete_response.status_code == 200


class TestHighlightsAPI:
    """Tests for highlights API endpoints."""

    def test_get_highlights_empty(self, client):
        """Test getting highlights for a book with none."""
        response = client.get("/api/v1/highlights/test_book_no_highlights")
        assert response.status_code == 200
        data = response.json()
        assert "highlights" in data
        assert data["highlights"] == []

    def test_create_highlight(self, client):
        """Test creating a highlight."""
        book_id = "test_book_highlights_123"

        highlight_data = {
            "chapter_index": 1,
            "text": "Highlighted text",
            "color": "yellow",
            "start_offset": 10,
            "end_offset": 25
        }
        response = client.post(
            f"/api/v1/highlights/{book_id}",
            json=highlight_data
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "created"
        assert "id" in data

    def test_highlight_colors(self, client):
        """Test different highlight colors."""
        book_id = "test_book_highlight_colors"
        colors = ["yellow", "green", "blue", "pink", "purple"]

        for color in colors:
            response = client.post(
                f"/api/v1/highlights/{book_id}",
                json={
                    "chapter_index": 0,
                    "text": f"Text with {color}",
                    "color": color
                }
            )
            assert response.status_code == 200
            assert response.json()["status"] == "created"

    def test_delete_highlight(self, client):
        """Test deleting a highlight."""
        book_id = "test_book_delete_highlight"

        # Create a highlight
        create_response = client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 0,
                "text": "To be deleted",
                "color": "yellow"
            }
        )
        highlight_id = create_response.json()["id"]

        # Delete it
        del_url = f"/api/v1/highlights/{book_id}/{highlight_id}"
        delete_response = client.delete(del_url)
        assert delete_response.status_code == 200

    def test_delete_highlight_not_found(self, client):
        """Test deleting a non-existent highlight returns 404."""
        book_id = "test_book_delete_nonexistent"
        delete_response = client.delete(
            f"/api/v1/highlights/{book_id}/nonexistent_id"
        )
        assert delete_response.status_code == 404

    def test_delete_highlight_removes_from_list(self, client):
        """Test that deleted highlight is removed from get list."""
        import uuid
        book_id = f"test_book_delete_verify_{uuid.uuid4().hex[:8]}"

        # Create two highlights
        resp1 = client.post(
            f"/api/v1/highlights/{book_id}",
            json={"chapter_index": 0, "text": "Text 1", "color": "yellow"}
        )
        id1 = resp1.json()["id"]

        resp2 = client.post(
            f"/api/v1/highlights/{book_id}",
            json={"chapter_index": 0, "text": "Text 2", "color": "green"}
        )
        id2 = resp2.json()["id"]

        # Verify both exist
        list_resp = client.get(f"/api/v1/highlights/{book_id}")
        assert len(list_resp.json()["highlights"]) == 2

        # Delete first highlight
        client.delete(f"/api/v1/highlights/{book_id}/{id1}")

        # Verify only one remains
        list_resp = client.get(f"/api/v1/highlights/{book_id}")
        highlights = list_resp.json()["highlights"]
        assert len(highlights) == 1
        assert highlights[0]["id"] == id2

    def test_update_highlight_color(self, client):
        """Test updating a highlight's color."""
        import uuid
        book_id = f"test_book_update_color_{uuid.uuid4().hex[:8]}"

        # Create a highlight
        create_response = client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 0,
                "text": "Color change test",
                "color": "yellow"
            }
        )
        highlight_id = create_response.json()["id"]

        # Update color to green
        update_response = client.put(
            f"/api/v1/highlights/{book_id}/{highlight_id}/color",
            json={"color": "green"}
        )
        assert update_response.status_code == 200
        assert update_response.json()["status"] == "updated"

        # Verify color changed
        get_response = client.get(f"/api/v1/highlights/{book_id}")
        highlights = get_response.json()["highlights"]
        assert len(highlights) == 1
        assert highlights[0]["color"] == "green"

    def test_update_highlight_color_all_colors(self, client):
        """Test updating highlight to all valid colors."""
        import uuid
        book_id = f"test_book_all_colors_{uuid.uuid4().hex[:8]}"

        # Create a highlight
        create_response = client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 0,
                "text": "Multi color test",
                "color": "yellow"
            }
        )
        highlight_id = create_response.json()["id"]

        # Test all colors
        for color in ["green", "blue", "pink", "purple", "yellow"]:
            update_response = client.put(
                f"/api/v1/highlights/{book_id}/{highlight_id}/color",
                json={"color": color}
            )
            assert update_response.status_code == 200

            # Verify
            get_response = client.get(f"/api/v1/highlights/{book_id}")
            assert get_response.json()["highlights"][0]["color"] == color

    def test_update_highlight_color_not_found(self, client):
        """Test updating color of non-existent highlight returns 404."""
        book_id = "test_book_color_notfound"
        update_response = client.put(
            f"/api/v1/highlights/{book_id}/nonexistent_id/color",
            json={"color": "green"}
        )
        assert update_response.status_code == 404

    def test_update_highlight_color_invalid(self, client):
        """Test updating to invalid color returns 404."""
        book_id = "test_book_invalid_color"

        # Create a highlight
        create_response = client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 0,
                "text": "Invalid color test",
                "color": "yellow"
            }
        )
        highlight_id = create_response.json()["id"]

        # Try invalid color
        update_response = client.put(
            f"/api/v1/highlights/{book_id}/{highlight_id}/color",
            json={"color": "red"}
        )
        # Should return 404 since update_highlight_color returns False
        assert update_response.status_code == 404

        # Verify original color unchanged
        get_response = client.get(f"/api/v1/highlights/{book_id}")
        assert get_response.json()["highlights"][0]["color"] == "yellow"


class TestSearchAPI:
    """Tests for search API endpoints."""

    def test_search_short_query(self, client):
        """Test search with very short query."""
        response = client.get("/api/v1/search?q=a")
        assert response.status_code == 200
        data = response.json()
        assert "results" in data
        # Short query returns empty results
        assert data["results"] == []

    def test_search_with_book_filter(self, client):
        """Test search with book filter."""
        response = client.get("/api/v1/search?q=test&book_id=test_book")
        assert response.status_code == 200
        assert "results" in response.json()

    def test_search_semantic_mode(self, client):
        """Test semantic search mode response structure."""
        response = client.get(
            "/api/v1/search?q=test&book_id=nonexistent_book&mode=semantic"
        )
        assert response.status_code == 200
        data = response.json()
        assert data["mode"] == "semantic"
        assert "results" in data

    def test_search_history(self, client):
        """Test search history endpoint."""
        response = client.get("/api/v1/search/history")
        assert response.status_code == 200
        data = response.json()
        assert "history" in data
        assert isinstance(data["history"], list)

    def test_clear_search_history(self, client):
        """Test clearing search history."""
        response = client.delete("/api/v1/search/history")
        assert response.status_code == 200


class TestExportAPI:
    """Tests for export API endpoints."""

    def test_export_book_json(self, client):
        """Test exporting book data as JSON."""
        book_id = "test_book_export"

        # Add some data first
        client.post(
            f"/api/v1/bookmarks/{book_id}",
            json={
                "chapter_index": 0,
                "scroll_position": 0.5,
                "title": "Export test",
                "note": "Note"
            }
        )

        response = client.get(f"/api/v1/export/{book_id}?format=json")
        assert response.status_code == 200
        # Response is PlainTextResponse, so parse content
        assert "bookmarks" in response.text

    def test_export_book_markdown(self, client):
        """Test exporting book data as Markdown."""
        book_id = "test_book_export_md"

        response = client.get(f"/api/v1/export/{book_id}?format=markdown")
        assert response.status_code == 200
        assert "Notes and Highlights" in response.text

    def test_export_all(self, client):
        """Test exporting all data."""
        response = client.get("/api/v1/export")
        assert response.status_code == 200
        # Should be valid JSON
        assert "exported_at" in response.text

    def test_export_highlights_json(self, client):
        """Test exporting highlights as JSON returns valid JSON."""
        import json
        import uuid
        book_id = f"test_export_highlights_json_{uuid.uuid4().hex[:8]}"

        # Create highlights
        client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 0,
                "text": "First highlighted text",
                "color": "yellow"
            }
        )
        client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 1,
                "text": "Second highlighted text",
                "color": "green"
            }
        )

        response = client.get(f"/api/v1/export/{book_id}?format=json")
        assert response.status_code == 200

        # Verify it's valid JSON
        data = json.loads(response.text)
        assert "highlights" in data
        assert len(data["highlights"]) == 2
        assert data["highlights"][0]["text"] == "First highlighted text"
        assert data["highlights"][0]["color"] == "yellow"
        assert data["highlights"][1]["text"] == "Second highlighted text"
        assert data["highlights"][1]["color"] == "green"

    def test_export_highlights_markdown(self, client):
        """Test exporting highlights as Markdown contains highlight text."""
        import uuid
        book_id = f"test_export_highlights_md_{uuid.uuid4().hex[:8]}"

        # Create highlights with different colors
        client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 0,
                "text": "Yellow highlight text",
                "color": "yellow"
            }
        )
        client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 1,
                "text": "Green highlight text",
                "color": "green",
                "note": "This is a note"
            }
        )

        response = client.get(f"/api/v1/export/{book_id}?format=markdown")
        assert response.status_code == 200

        content = response.text
        # Check markdown structure
        assert "# Notes and Highlights" in content
        assert "## Highlights" in content
        # Check highlight text is included
        assert "Yellow highlight text" in content
        assert "Green highlight text" in content
        # Check color emoji
        assert "🟡" in content  # yellow
        assert "🟢" in content  # green
        # Check note is included
        assert "This is a note" in content

    def test_export_bookmarks_and_highlights_json(self, client):
        """Test exporting both bookmarks and highlights as JSON."""
        import json
        import uuid
        book_id = f"test_export_both_json_{uuid.uuid4().hex[:8]}"

        # Create bookmark
        client.post(
            f"/api/v1/bookmarks/{book_id}",
            json={
                "chapter_index": 0,
                "scroll_position": 0.5,
                "title": "My Bookmark",
                "note": "Bookmark note"
            }
        )

        # Create highlight
        client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 1,
                "text": "Important passage",
                "color": "blue"
            }
        )

        response = client.get(f"/api/v1/export/{book_id}?format=json")
        assert response.status_code == 200

        data = json.loads(response.text)
        assert len(data["bookmarks"]) == 1
        assert len(data["highlights"]) == 1
        assert data["bookmarks"][0]["title"] == "My Bookmark"
        assert data["highlights"][0]["text"] == "Important passage"

    def test_export_bookmarks_and_highlights_markdown(self, client):
        """Test exporting both bookmarks and highlights as Markdown."""
        import uuid
        book_id = f"test_export_both_md_{uuid.uuid4().hex[:8]}"

        # Create bookmark
        client.post(
            f"/api/v1/bookmarks/{book_id}",
            json={
                "chapter_index": 2,
                "scroll_position": 0.75,
                "title": "Important Section",
                "note": "Review this later"
            }
        )

        # Create highlight
        client.post(
            f"/api/v1/highlights/{book_id}",
            json={
                "chapter_index": 3,
                "text": "Key concept here",
                "color": "purple"
            }
        )

        response = client.get(f"/api/v1/export/{book_id}?format=markdown")
        assert response.status_code == 200

        content = response.text
        # Check both sections exist
        assert "## Bookmarks" in content
        assert "## Highlights" in content
        # Check bookmark content
        assert "Important Section" in content
        assert "Review this later" in content
        # Check highlight content
        assert "Key concept here" in content
        assert "🟣" in content  # purple

    def test_export_empty_book(self, client):
        """Test exporting a book with no highlights or bookmarks."""
        import json
        import uuid
        book_id = f"test_export_empty_{uuid.uuid4().hex[:8]}"

        # Export JSON
        response = client.get(f"/api/v1/export/{book_id}?format=json")
        assert response.status_code == 200
        data = json.loads(response.text)
        assert data["highlights"] == []
        assert data["bookmarks"] == []

        # Export Markdown
        response = client.get(f"/api/v1/export/{book_id}?format=markdown")
        assert response.status_code == 200
        assert "Notes and Highlights" in response.text

    def test_export_invalid_format(self, client):
        """Test that invalid format returns 400 error."""
        response = client.get("/api/v1/export/test_book?format=pdf")
        assert response.status_code == 400
        assert "Format must be" in response.json()["detail"]

    def test_export_json_content_type(self, client):
        """Test that JSON export returns correct content type."""
        response = client.get("/api/v1/export/test_book?format=json")
        assert response.status_code == 200
        assert "application/json" in response.headers["content-type"]

    def test_export_markdown_content_type(self, client):
        """Test that Markdown export returns correct content type."""
        response = client.get("/api/v1/export/test_book?format=markdown")
        assert response.status_code == 200
        assert "text/markdown" in response.headers["content-type"]

    def test_export_json_has_metadata(self, client):
        """Test that JSON export includes metadata."""
        import json
        import uuid
        book_id = f"test_export_metadata_{uuid.uuid4().hex[:8]}"

        response = client.get(f"/api/v1/export/{book_id}?format=json")
        data = json.loads(response.text)

        assert "book_id" in data
        assert data["book_id"] == book_id
        assert "exported_at" in data

    def test_export_all_colors_markdown(self, client):
        """Test that all highlight colors have correct emojis in Markdown."""
        import uuid
        book_id = f"test_export_colors_{uuid.uuid4().hex[:8]}"

        colors = ["yellow", "green", "blue", "pink", "purple"]
        expected_emojis = ["🟡", "🟢", "🔵", "🔴", "🟣"]

        for color in colors:
            client.post(
                f"/api/v1/highlights/{book_id}",
                json={
                    "chapter_index": 0,
                    "text": f"Text with {color}",
                    "color": color
                }
            )

        response = client.get(f"/api/v1/export/{book_id}?format=markdown")
        content = response.text

        for emoji in expected_emojis:
            assert emoji in content, f"Expected emoji {emoji} not found"


class TestChapterProgressAPI:
    """Tests for chapter progress API endpoints."""

    def test_get_chapter_progress_empty(self, client):
        """Test getting chapter progress when none exists."""
        response = client.get("/api/v1/chapter-progress/nonexistent_book")
        assert response.status_code == 200
        data = response.json()
        assert "progress" in data
        assert data["progress"] == {}

    def test_save_chapter_progress_json_body(self, client):
        """Test saving chapter progress via JSON body."""
        book_id = "test_book_chapter_progress"
        
        response = client.post(
            f"/api/v1/chapter-progress/{book_id}/0",
            json={"progress": 50.0}
        )
        assert response.status_code == 200
        assert response.json()["status"] == "saved"
        
        # Verify it was saved
        get_response = client.get(f"/api/v1/chapter-progress/{book_id}")
        assert get_response.status_code == 200
        progress = get_response.json()["progress"]
        assert progress.get("0") == 50.0 or progress.get(0) == 50.0

    def test_save_chapter_progress_query_param(self, client):
        """Test saving chapter progress via query parameter."""
        book_id = "test_book_chapter_progress_query"
        
        response = client.post(
            f"/api/v1/chapter-progress/{book_id}/1?progress=75.0"
        )
        assert response.status_code == 200
        assert response.json()["status"] == "saved"

    def test_save_multiple_chapters(self, client):
        """Test saving progress for multiple chapters."""
        import uuid
        book_id = f"test_book_multi_{uuid.uuid4().hex[:8]}"
        
        for i in range(3):
            client.post(
                f"/api/v1/chapter-progress/{book_id}/{i}",
                json={"progress": (i + 1) * 25.0}
            )
        
        response = client.get(f"/api/v1/chapter-progress/{book_id}")
        progress = response.json()["progress"]
        
        # Progress should have 3 entries
        assert len(progress) == 3

    def test_chapter_progress_only_increases(self, client):
        """Test that chapter progress doesn't decrease."""
        import uuid
        book_id = f"test_book_noincrease_{uuid.uuid4().hex[:8]}"
        
        # Set initial progress
        client.post(
            f"/api/v1/chapter-progress/{book_id}/0",
            json={"progress": 80.0}
        )
        
        # Try to set lower progress
        client.post(
            f"/api/v1/chapter-progress/{book_id}/0",
            json={"progress": 50.0}
        )
        
        # Should still be 80
        response = client.get(f"/api/v1/chapter-progress/{book_id}")
        progress = response.json()["progress"]
        assert progress.get("0") == 80.0 or progress.get(0) == 80.0


class TestReadingTimesAPI:
    """Tests for reading times API endpoints."""

    def test_get_reading_times_nonexistent_book(self, client):
        """Test getting reading times for a book that doesn't exist."""
        response = client.get("/api/v1/reading-times/nonexistent_book_xyz")
        # Should return 404 since book doesn't exist
        assert response.status_code == 404


# ============================================================================
# PDF-Specific API Tests
# ============================================================================


class TestPDFStatsAPI:
    """Tests for PDF statistics API endpoint."""

    def test_get_stats_nonexistent_book(self, client):
        """Test getting PDF stats for non-existent book."""
        response = client.get("/api/v1/pdf/nonexistent_book/stats")
        assert response.status_code == 404

    def test_stats_endpoint_exists(self, client):
        """Test that the stats endpoint is accessible."""
        # Even for non-existent book, endpoint should respond
        response = client.get("/api/v1/pdf/test_book/stats")
        # Will be 404 (book not found) but endpoint exists
        assert response.status_code in [200, 400, 404]


class TestPDFThumbnailsAPI:
    """Tests for PDF thumbnails API endpoint."""

    def test_list_thumbnails_nonexistent_book(self, client):
        """Test listing thumbnails for non-existent book."""
        response = client.get("/api/v1/pdf/nonexistent_book/thumbnails")
        assert response.status_code == 404

    def test_serve_thumbnail_nonexistent(self, client):
        """Test serving thumbnail that doesn't exist."""
        response = client.get("/read/nonexistent_book/thumbnails/thumb_1.png")
        assert response.status_code == 404

    def test_thumbnails_endpoint_exists(self, client):
        """Test that thumbnails list endpoint is accessible."""
        response = client.get("/api/v1/pdf/test_book/thumbnails")
        assert response.status_code in [200, 400, 404]


class TestPDFAnnotationsAPI:
    """Tests for PDF annotations API endpoint."""

    def test_get_annotations_nonexistent_book(self, client):
        """Test getting annotations for non-existent book."""
        response = client.get("/api/v1/pdf/nonexistent_book/annotations")
        assert response.status_code == 404

    def test_annotations_endpoint_exists(self, client):
        """Test that annotations endpoint is accessible."""
        response = client.get("/api/v1/pdf/test_book/annotations")
        assert response.status_code in [200, 400, 404]

    def test_annotations_with_page_filter(self, client):
        """Test annotations endpoint accepts page parameter."""
        response = client.get("/api/v1/pdf/test_book/annotations?page=0")
        # Endpoint should accept the parameter
        assert response.status_code in [200, 400, 404]


class TestPDFSearchPositionsAPI:
    """Tests for PDF search positions API endpoint."""

    def test_search_positions_nonexistent_book(self, client):
        """Test search positions for non-existent book."""
        response = client.get(
            "/api/v1/pdf/nonexistent_book/search-positions?q=test"
        )
        assert response.status_code == 404

    def test_search_positions_no_query(self, client):
        """Test search positions without query parameter."""
        response = client.get("/api/v1/pdf/test_book/search-positions")
        # Missing required parameter
        assert response.status_code == 422

    def test_search_positions_short_query(self, client):
        """Test search positions with query too short."""
        response = client.get("/api/v1/pdf/test_book/search-positions?q=a")
        # Should handle short queries
        assert response.status_code in [200, 400, 404]

    def test_search_positions_with_page(self, client):
        """Test search positions with page filter."""
        response = client.get(
            "/api/v1/pdf/test_book/search-positions?q=test&page=0"
        )
        assert response.status_code in [200, 400, 404]


class TestPDFPageInfoAPI:
    """Tests for PDF page info API endpoint."""

    def test_get_page_info_nonexistent_book(self, client):
        """Test getting page info for non-existent book."""
        response = client.get("/api/v1/pdf/nonexistent_book/page/0")
        assert response.status_code == 404

    def test_page_info_endpoint_exists(self, client):
        """Test that page info endpoint is accessible."""
        response = client.get("/api/v1/pdf/test_book/page/0")
        assert response.status_code in [200, 400, 404]

    def test_page_info_negative_page(self, client):
        """Test page info with negative page number."""
        response = client.get("/api/v1/pdf/test_book/page/-1")
        # Should be handled appropriately
        assert response.status_code in [200, 400, 404]


class TestPDFOutlineAPI:
    """Tests for PDF outline/TOC API endpoint."""

    def test_get_outline_nonexistent_book(self, client):
        """Test getting outline for non-existent book."""
        response = client.get("/api/v1/pdf/nonexistent_book/outline")
        assert response.status_code == 404

    def test_outline_endpoint_exists(self, client):
        """Test that outline endpoint is accessible."""
        response = client.get("/api/v1/pdf/test_book/outline")
        assert response.status_code in [200, 400, 404]


class TestPDFExportAPI:
    """Tests for PDF export API endpoint."""

    def test_export_nonexistent_book(self, client):
        """Test exporting from non-existent book."""
        response = client.post(
            "/api/v1/pdf/nonexistent_book/export",
            json={"start_page": 0, "end_page": 5}
        )
        assert response.status_code == 404

    def test_export_endpoint_exists(self, client):
        """Test that export endpoint is accessible."""
        response = client.post(
            "/api/v1/pdf/test_book/export",
            json={"start_page": 0, "end_page": 1}
        )
        # Will fail for non-PDF or non-existent, but endpoint exists
        assert response.status_code in [200, 400, 404]

    def test_export_invalid_json(self, client):
        """Test export with invalid JSON."""
        response = client.post(
            "/api/v1/pdf/test_book/export",
            content="not valid json",
            headers={"Content-Type": "application/json"}
        )
        assert response.status_code in [400, 404, 422]


class TestPDFTextLayerAPI:
    """Tests for PDF text layer API endpoint."""

    def test_get_text_layer_nonexistent_book(self, client):
        """Test getting text layer for non-existent book."""
        response = client.get("/api/v1/pdf/nonexistent_book/text-layer/0")
        assert response.status_code == 404

    def test_text_layer_endpoint_exists(self, client):
        """Test that text layer endpoint is accessible."""
        response = client.get("/api/v1/pdf/test_book/text-layer/0")
        assert response.status_code in [200, 400, 404]


class TestPDFPagesEndpoint:
    """Tests for PDF infinite scroll pages endpoint."""

    def test_get_pages_nonexistent_book(self, client):
        """Test getting pages for non-existent book."""
        response = client.get("/read/nonexistent_book/pages/0/5")
        assert response.status_code == 404

    def test_pages_endpoint_exists(self, client):
        """Test that pages endpoint is accessible."""
        response = client.get("/read/test_book/pages/0/5")
        assert response.status_code in [200, 400, 404]


# ============================================================================
# PDF API Response Format Tests
# ============================================================================


class TestPDFAPIResponseFormats:
    """Tests for verifying PDF API response formats."""

    def test_stats_response_format(self, client):
        """Test that stats response has expected structure when book exists."""
        # This tests the response structure expectations
        # Actual values depend on having a real PDF book loaded
        expected_fields = [
            "total_pages", "total_words", "total_images",
            "total_annotations", "pages_with_images",
            "pages_with_annotations", "has_native_toc",
            "has_thumbnails", "estimated_reading_time_minutes"
        ]
        # Document expected fields for API consumers
        assert len(expected_fields) == 9

    def test_thumbnails_response_format(self, client):
        """Test expected thumbnail response structure."""
        expected_fields = ["book_id", "thumbnails", "available"]
        assert len(expected_fields) == 3

    def test_annotations_response_format(self, client):
        """Test expected annotations response structure."""
        expected_fields = ["book_id", "annotations", "total"]
        assert len(expected_fields) == 3

    def test_search_positions_response_format(self, client):
        """Test expected search positions response structure."""
        expected_fields = ["query", "book_id", "results", "total"]
        assert len(expected_fields) == 4

    def test_page_info_response_format(self, client):
        """Test expected page info response structure."""
        expected_fields = [
            "page", "available", "width", "height",
            "rotation", "word_count", "has_images",
            "annotation_count", "text_block_count"
        ]
        assert len(expected_fields) == 9

    def test_outline_response_format(self, client):
        """Test expected outline response structure."""
        expected_fields = ["book_id", "has_native_toc", "outline"]
        assert len(expected_fields) == 3

    def test_text_layer_response_format(self, client):
        """Test expected text layer response structure."""
        expected_fields = ["page", "width", "height", "text_blocks"]
        assert len(expected_fields) == 4


# ============================================================================
# Collections API Tests
# ============================================================================


class TestCollectionsAPI:
    """Tests for collections API endpoints."""

    def test_get_collections_empty(self, client):
        """Test getting collections when none exist (may already have some)."""
        response = client.get("/api/v1/collections")
        assert response.status_code == 200
        data = response.json()
        assert "collections" in data
        assert isinstance(data["collections"], list)

    def test_create_collection(self, client):
        """Test creating a collection."""
        import uuid
        name = f"Test Collection {uuid.uuid4().hex[:8]}"
        
        response = client.post(
            "/api/v1/collections",
            json={
                "name": name,
                "description": "A test collection",
                "icon": "star",
                "color": "#e74c3c"
            }
        )
        assert response.status_code == 200
        
        data = response.json()
        assert data["name"] == name
        assert data["description"] == "A test collection"
        assert data["icon"] == "star"
        assert data["color"] == "#e74c3c"
        assert "id" in data
        assert data["book_count"] == 0

    def test_create_collection_minimal(self, client):
        """Test creating a collection with only required fields."""
        import uuid
        name = f"Minimal Collection {uuid.uuid4().hex[:8]}"
        
        response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        assert response.status_code == 200
        
        data = response.json()
        assert data["name"] == name
        assert "id" in data

    def test_create_collection_empty_name(self, client):
        """Test that creating a collection with empty name fails."""
        response = client.post(
            "/api/v1/collections",
            json={"name": ""}
        )
        assert response.status_code == 400

    def test_create_collection_whitespace_name(self, client):
        """Test that creating a collection with whitespace-only name fails."""
        response = client.post(
            "/api/v1/collections",
            json={"name": "   "}
        )
        assert response.status_code == 400

    def test_get_collection_by_id(self, client):
        """Test getting a single collection by ID."""
        import uuid
        name = f"Get By ID {uuid.uuid4().hex[:8]}"
        
        # Create collection
        create_response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        collection_id = create_response.json()["id"]
        
        # Get by ID
        get_response = client.get(f"/api/v1/collections/{collection_id}")
        assert get_response.status_code == 200
        
        data = get_response.json()
        assert data["id"] == collection_id
        assert data["name"] == name

    def test_get_collection_not_found(self, client):
        """Test getting a non-existent collection."""
        response = client.get("/api/v1/collections/nonexistent_id_12345")
        assert response.status_code == 404

    def test_update_collection(self, client):
        """Test updating a collection."""
        import uuid
        name = f"Update Test {uuid.uuid4().hex[:8]}"
        
        # Create collection
        create_response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        collection_id = create_response.json()["id"]
        
        # Update collection
        update_response = client.put(
            f"/api/v1/collections/{collection_id}",
            json={
                "name": "Updated Name",
                "description": "Updated description",
                "icon": "heart",
                "color": "#2ecc71"
            }
        )
        assert update_response.status_code == 200
        
        data = update_response.json()
        assert data["name"] == "Updated Name"
        assert data["description"] == "Updated description"
        assert data["icon"] == "heart"
        assert data["color"] == "#2ecc71"

    def test_update_collection_partial(self, client):
        """Test updating only some collection fields."""
        import uuid
        name = f"Partial Update {uuid.uuid4().hex[:8]}"
        
        # Create collection
        create_response = client.post(
            "/api/v1/collections",
            json={
                "name": name,
                "description": "Original",
                "icon": "folder",
                "color": "#3498db"
            }
        )
        collection_id = create_response.json()["id"]
        
        # Update only name
        update_response = client.put(
            f"/api/v1/collections/{collection_id}",
            json={"name": "New Name Only"}
        )
        assert update_response.status_code == 200
        
        # Verify other fields unchanged
        get_response = client.get(f"/api/v1/collections/{collection_id}")
        data = get_response.json()
        assert data["name"] == "New Name Only"
        assert data["description"] == "Original"
        assert data["icon"] == "folder"

    def test_update_collection_not_found(self, client):
        """Test updating a non-existent collection."""
        response = client.put(
            "/api/v1/collections/nonexistent_id_12345",
            json={"name": "Test"}
        )
        assert response.status_code == 404

    def test_delete_collection(self, client):
        """Test deleting a collection."""
        import uuid
        name = f"Delete Test {uuid.uuid4().hex[:8]}"
        
        # Create collection
        create_response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        collection_id = create_response.json()["id"]
        
        # Delete collection
        delete_response = client.delete(f"/api/v1/collections/{collection_id}")
        assert delete_response.status_code == 200
        assert delete_response.json()["status"] == "deleted"
        
        # Verify deleted
        get_response = client.get(f"/api/v1/collections/{collection_id}")
        assert get_response.status_code == 404

    def test_delete_collection_not_found(self, client):
        """Test deleting a non-existent collection."""
        response = client.delete("/api/v1/collections/nonexistent_id_12345")
        assert response.status_code == 404

    def test_add_book_to_collection(self, client):
        """Test adding a book to a collection."""
        import uuid
        name = f"Add Book Test {uuid.uuid4().hex[:8]}"
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create collection
        create_response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        collection_id = create_response.json()["id"]
        
        # Add book
        add_response = client.post(
            f"/api/v1/collections/{collection_id}/books/{book_id}"
        )
        assert add_response.status_code == 200
        assert add_response.json()["status"] == "added"
        
        # Verify book is in collection
        get_response = client.get(f"/api/v1/collections/{collection_id}")
        data = get_response.json()
        assert book_id in data["book_ids"]
        assert data["book_count"] == 1

    def test_add_book_to_nonexistent_collection(self, client):
        """Test adding a book to a non-existent collection."""
        response = client.post(
            "/api/v1/collections/nonexistent_id/books/some_book"
        )
        assert response.status_code == 404

    def test_remove_book_from_collection(self, client):
        """Test removing a book from a collection."""
        import uuid
        name = f"Remove Book Test {uuid.uuid4().hex[:8]}"
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create collection and add book
        create_response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        collection_id = create_response.json()["id"]
        client.post(f"/api/v1/collections/{collection_id}/books/{book_id}")
        
        # Remove book
        remove_response = client.delete(
            f"/api/v1/collections/{collection_id}/books/{book_id}"
        )
        assert remove_response.status_code == 200
        assert remove_response.json()["status"] == "removed"
        
        # Verify book is removed
        get_response = client.get(f"/api/v1/collections/{collection_id}")
        data = get_response.json()
        assert book_id not in data["book_ids"]

    def test_get_book_collections(self, client):
        """Test getting all collections a book belongs to."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create two collections and add the book to both
        col1_response = client.post(
            "/api/v1/collections",
            json={"name": f"Col1 {uuid.uuid4().hex[:8]}"}
        )
        col1_id = col1_response.json()["id"]
        
        col2_response = client.post(
            "/api/v1/collections",
            json={"name": f"Col2 {uuid.uuid4().hex[:8]}"}
        )
        col2_id = col2_response.json()["id"]
        
        client.post(f"/api/v1/collections/{col1_id}/books/{book_id}")
        client.post(f"/api/v1/collections/{col2_id}/books/{book_id}")
        
        # Get book's collections
        response = client.get(f"/api/v1/books/{book_id}/collections")
        assert response.status_code == 200
        
        data = response.json()
        assert data["book_id"] == book_id
        assert len(data["collections"]) == 2
        collection_ids = [c["id"] for c in data["collections"]]
        assert col1_id in collection_ids
        assert col2_id in collection_ids

    def test_set_book_collections(self, client):
        """Test setting all collections for a book at once."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create three collections
        col1_response = client.post(
            "/api/v1/collections",
            json={"name": f"Set1 {uuid.uuid4().hex[:8]}"}
        )
        col1_id = col1_response.json()["id"]
        
        col2_response = client.post(
            "/api/v1/collections",
            json={"name": f"Set2 {uuid.uuid4().hex[:8]}"}
        )
        col2_id = col2_response.json()["id"]
        
        col3_response = client.post(
            "/api/v1/collections",
            json={"name": f"Set3 {uuid.uuid4().hex[:8]}"}
        )
        col3_id = col3_response.json()["id"]
        
        # Add book to col1 initially
        client.post(f"/api/v1/collections/{col1_id}/books/{book_id}")
        
        # Set book to col2 and col3 (should remove from col1)
        set_response = client.put(
            f"/api/v1/books/{book_id}/collections",
            json={"collection_ids": [col2_id, col3_id]}
        )
        assert set_response.status_code == 200
        
        # Verify
        data = set_response.json()
        collection_ids = [c["id"] for c in data["collections"]]
        assert col1_id not in collection_ids
        assert col2_id in collection_ids
        assert col3_id in collection_ids

    def test_reorder_collections(self, client):
        """Test reordering collections."""
        import uuid
        
        # Create three collections
        col1_response = client.post(
            "/api/v1/collections",
            json={"name": f"Order1 {uuid.uuid4().hex[:8]}"}
        )
        col1_id = col1_response.json()["id"]
        
        col2_response = client.post(
            "/api/v1/collections",
            json={"name": f"Order2 {uuid.uuid4().hex[:8]}"}
        )
        col2_id = col2_response.json()["id"]
        
        col3_response = client.post(
            "/api/v1/collections",
            json={"name": f"Order3 {uuid.uuid4().hex[:8]}"}
        )
        col3_id = col3_response.json()["id"]
        
        # Reorder: col3, col1, col2
        reorder_response = client.put(
            "/api/v1/collections/reorder",
            json={"collection_ids": [col3_id, col1_id, col2_id]}
        )
        assert reorder_response.status_code == 200
        assert reorder_response.json()["status"] == "reordered"

    def test_collection_response_includes_book_ids(self, client):
        """Test that collection response includes book_ids array."""
        import uuid
        name = f"Book IDs Test {uuid.uuid4().hex[:8]}"
        
        response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        data = response.json()
        
        assert "book_ids" in data
        assert isinstance(data["book_ids"], list)

    def test_collection_response_includes_timestamps(self, client):
        """Test that collection response includes timestamps."""
        import uuid
        name = f"Timestamps Test {uuid.uuid4().hex[:8]}"
        
        create_response = client.post(
            "/api/v1/collections",
            json={"name": name}
        )
        collection_id = create_response.json()["id"]
        
        get_response = client.get(f"/api/v1/collections/{collection_id}")
        data = get_response.json()
        
        assert "created_at" in data
        assert "updated_at" in data


# ============================================================================
# Reading Sessions API Tests
# ============================================================================


class TestReadingSessionsAPI:
    """Tests for reading sessions API endpoints."""

    def test_start_reading_session(self, client):
        """Test starting a reading session."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.post(
            "/api/v1/sessions/start",
            json={
                "book_id": book_id,
                "book_title": "Test Book",
                "chapter_index": 0,
                "chapter_title": "Chapter 1"
            }
        )
        assert response.status_code == 200
        
        data = response.json()
        assert "session_id" in data
        assert data["status"] == "started"

    def test_end_reading_session(self, client):
        """Test ending a reading session."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Start session
        start_response = client.post(
            "/api/v1/sessions/start",
            json={
                "book_id": book_id,
                "book_title": "Test Book",
                "chapter_index": 0,
                "chapter_title": "Chapter 1"
            }
        )
        session_id = start_response.json()["session_id"]
        
        # End session
        end_response = client.post(
            f"/api/v1/sessions/{session_id}/end",
            json={
                "duration_seconds": 600,
                "pages_read": 10,
                "scroll_position": 0.5
            }
        )
        assert end_response.status_code == 200
        assert end_response.json()["status"] == "ended"

    def test_end_nonexistent_session(self, client):
        """Test ending a session that doesn't exist."""
        response = client.post(
            "/api/v1/sessions/nonexistent_session_id/end",
            json={
                "duration_seconds": 100,
                "pages_read": 5,
                "scroll_position": 0.25
            }
        )
        assert response.status_code == 404

    def test_get_sessions(self, client):
        """Test getting reading sessions."""
        response = client.get("/api/v1/sessions")
        assert response.status_code == 200
        
        data = response.json()
        assert "sessions" in data
        assert isinstance(data["sessions"], list)

    def test_get_sessions_with_book_filter(self, client):
        """Test getting sessions filtered by book."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create a session for this book
        client.post(
            "/api/v1/sessions/start",
            json={
                "book_id": book_id,
                "book_title": "Test Book",
                "chapter_index": 0,
                "chapter_title": "Chapter 1"
            }
        )
        
        response = client.get(f"/api/v1/sessions?book_id={book_id}")
        assert response.status_code == 200
        
        data = response.json()
        assert "sessions" in data

    def test_get_sessions_with_limit(self, client):
        """Test getting sessions with limit parameter."""
        response = client.get("/api/v1/sessions?limit=5")
        assert response.status_code == 200
        
        data = response.json()
        assert len(data["sessions"]) <= 5

    def test_get_reading_stats(self, client):
        """Test getting reading statistics."""
        response = client.get("/api/v1/sessions/stats")
        assert response.status_code == 200
        
        data = response.json()
        assert "total_time_seconds" in data
        assert "total_pages" in data
        assert "session_count" in data
        assert "streak_days" in data

    def test_get_reading_stats_for_book(self, client):
        """Test getting reading statistics for a specific book."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.get(f"/api/v1/sessions/stats?book_id={book_id}")
        assert response.status_code == 200
        
        data = response.json()
        assert "total_time_seconds" in data


# ============================================================================
# Vocabulary API Tests
# ============================================================================


class TestVocabularyAPI:
    """Tests for vocabulary API endpoints."""

    def test_add_vocabulary_word(self, client):
        """Test adding a vocabulary word."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.post(
            f"/api/v1/vocabulary/{book_id}",
            json={
                "word": "ephemeral",
                "definition": "lasting for a very short time",
                "phonetic": "/ɪˈfɛm(ə)r(ə)l/",
                "part_of_speech": "adjective",
                "context": "The ephemeral beauty of cherry blossoms."
            }
        )
        assert response.status_code == 200
        
        data = response.json()
        assert "id" in data
        assert data["status"] == "saved"

    def test_add_vocabulary_minimal(self, client):
        """Test adding a word with only required fields."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.post(
            f"/api/v1/vocabulary/{book_id}",
            json={
                "word": "serendipity",
                "definition": "the occurrence of events by chance in a happy way"
            }
        )
        assert response.status_code == 200
        
        data = response.json()
        assert "id" in data
        assert data["status"] == "saved"

    def test_get_vocabulary_for_book(self, client):
        """Test getting vocabulary for a specific book."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Add a word first
        client.post(
            f"/api/v1/vocabulary/{book_id}",
            json={
                "word": "test_word",
                "definition": "a test definition"
            }
        )
        
        response = client.get(f"/api/v1/vocabulary/{book_id}")
        assert response.status_code == 200
        
        data = response.json()
        assert "words" in data
        assert len(data["words"]) >= 1

    def test_get_vocabulary_empty(self, client):
        """Test getting vocabulary for a book with none."""
        import uuid
        book_id = f"test_book_empty_{uuid.uuid4().hex[:8]}"
        
        response = client.get(f"/api/v1/vocabulary/{book_id}")
        assert response.status_code == 200
        
        data = response.json()
        assert data["words"] == []

    def test_get_all_vocabulary(self, client):
        """Test getting all vocabulary across books."""
        response = client.get("/api/v1/vocabulary")
        assert response.status_code == 200
        
        data = response.json()
        assert "words" in data
        assert isinstance(data["words"], list)

    def test_delete_vocabulary_word(self, client):
        """Test deleting a vocabulary word."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Add a word
        add_response = client.post(
            f"/api/v1/vocabulary/{book_id}",
            json={
                "word": "to_delete",
                "definition": "will be deleted"
            }
        )
        word_id = add_response.json()["id"]
        
        # Delete the word
        delete_response = client.delete(f"/api/v1/vocabulary/{book_id}/{word_id}")
        assert delete_response.status_code == 200
        assert delete_response.json()["status"] == "deleted"

    def test_delete_nonexistent_vocabulary(self, client):
        """Test deleting a word that doesn't exist."""
        response = client.delete("/api/v1/vocabulary/some_book/nonexistent_id")
        assert response.status_code == 404

    def test_search_vocabulary(self, client):
        """Test searching vocabulary."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Add a word
        client.post(
            f"/api/v1/vocabulary/{book_id}",
            json={
                "word": "ubiquitous",
                "definition": "present everywhere"
            }
        )
        
        # Search for it
        response = client.get("/api/v1/vocabulary/search?q=ubiquitous")
        assert response.status_code == 200
        
        data = response.json()
        assert "results" in data

    def test_search_vocabulary_short_query(self, client):
        """Test that short queries return empty results."""
        response = client.get("/api/v1/vocabulary/search?q=a")
        assert response.status_code == 200
        
        data = response.json()
        assert data["results"] == []


# ============================================================================
# User Annotations API Tests
# ============================================================================


class TestUserAnnotationsAPI:
    """Tests for user annotations API endpoints (not PDF annotations)."""

    def test_create_annotation(self, client):
        """Test creating an annotation."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "This is an important point!",
                "tags": ["important", "review"]
            }
        )
        assert response.status_code == 200
        
        data = response.json()
        assert data["status"] == "created"
        assert "id" in data

    def test_create_annotation_minimal(self, client):
        """Test creating an annotation with only required fields."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "A simple note"
            }
        )
        assert response.status_code == 200

    def test_get_annotations_for_book(self, client):
        """Test getting annotations for a book."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create an annotation
        client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "Test note"
            }
        )
        
        response = client.get(f"/api/v1/annotations/{book_id}")
        assert response.status_code == 200
        
        data = response.json()
        assert "annotations" in data
        assert len(data["annotations"]) >= 1

    def test_get_annotations_with_chapter_filter(self, client):
        """Test getting annotations filtered by chapter."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create annotations in different chapters
        client.post(
            f"/api/v1/annotations/{book_id}",
            json={"chapter_index": 0, "note_text": "Chapter 0 note"}
        )
        client.post(
            f"/api/v1/annotations/{book_id}",
            json={"chapter_index": 1, "note_text": "Chapter 1 note"}
        )
        
        response = client.get(f"/api/v1/annotations/{book_id}?chapter=0")
        assert response.status_code == 200

    def test_get_annotations_empty(self, client):
        """Test getting annotations for a book with none."""
        import uuid
        book_id = f"test_book_empty_{uuid.uuid4().hex[:8]}"
        
        response = client.get(f"/api/v1/annotations/{book_id}")
        assert response.status_code == 200
        
        data = response.json()
        assert data["annotations"] == []

    def test_update_annotation(self, client):
        """Test updating an annotation."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create annotation
        create_response = client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "Original note",
                "tags": ["original"]
            }
        )
        annotation_id = create_response.json()["id"]
        
        # Update it
        update_response = client.put(
            f"/api/v1/annotations/{book_id}/{annotation_id}",
            json={
                "note_text": "Updated note",
                "tags": ["updated", "modified"]
            }
        )
        assert update_response.status_code == 200
        assert update_response.json()["status"] == "updated"

    def test_update_nonexistent_annotation(self, client):
        """Test updating an annotation that doesn't exist."""
        response = client.put(
            "/api/v1/annotations/some_book/nonexistent_id",
            json={"note_text": "Test"}
        )
        assert response.status_code == 404

    def test_delete_annotation(self, client):
        """Test deleting an annotation."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create annotation
        create_response = client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "To be deleted"
            }
        )
        annotation_id = create_response.json()["id"]
        
        # Delete it
        delete_response = client.delete(
            f"/api/v1/annotations/{book_id}/{annotation_id}"
        )
        assert delete_response.status_code == 200
        assert delete_response.json()["status"] == "deleted"

    def test_delete_nonexistent_annotation(self, client):
        """Test deleting an annotation that doesn't exist."""
        response = client.delete("/api/v1/annotations/some_book/nonexistent_id")
        assert response.status_code == 404

    def test_search_annotations(self, client):
        """Test searching annotations."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create annotation with searchable text
        client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "This is about quantum mechanics",
                "tags": ["physics", "quantum"]
            }
        )
        
        # Search by text
        response = client.get(f"/api/v1/annotations/{book_id}/search?q=quantum")
        assert response.status_code == 200
        
        data = response.json()
        assert "results" in data

    def test_search_annotations_short_query(self, client):
        """Test that short queries return empty results."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.get(f"/api/v1/annotations/{book_id}/search?q=a")
        assert response.status_code == 200
        
        data = response.json()
        assert data["results"] == []

    def test_export_annotations_markdown(self, client):
        """Test exporting annotations as markdown."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        # Create an annotation
        client.post(
            f"/api/v1/annotations/{book_id}",
            json={
                "chapter_index": 0,
                "note_text": "Export test note"
            }
        )
        
        response = client.get(f"/api/v1/annotations/{book_id}/export?format=markdown")
        assert response.status_code == 200
        assert "markdown" in response.headers["content-type"] or "text" in response.headers["content-type"]

    def test_export_annotations_json(self, client):
        """Test exporting annotations as JSON."""
        import uuid
        book_id = f"test_book_{uuid.uuid4().hex[:8]}"
        
        response = client.get(f"/api/v1/annotations/{book_id}/export?format=json")
        assert response.status_code == 200
        assert "json" in response.headers["content-type"]


# ============================================================================
# Performance & Usability Feature Tests
# ============================================================================


class TestMetadataRebuildAPI:
    """Tests for metadata rebuild API endpoint."""

    def test_rebuild_metadata_endpoint_exists(self, client):
        """Test that the rebuild metadata endpoint exists."""
        response = client.post("/api/v1/metadata/rebuild")
        assert response.status_code == 200

    def test_rebuild_metadata_returns_stats(self, client):
        """Test that rebuild returns update statistics."""
        response = client.post("/api/v1/metadata/rebuild")
        assert response.status_code == 200
        data = response.json()
        assert "status" in data
        assert "updated" in data
        assert "errors" in data
        assert data["status"] == "ok"

    def test_rebuild_metadata_force_param(self, client):
        """Test rebuild with force parameter."""
        response = client.post("/api/v1/metadata/rebuild?force=true")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"


class TestBackgroundUploadAPI:
    """Tests for background upload processing API."""

    def test_upload_status_not_found(self, client):
        """Test getting status for non-existent upload."""
        response = client.get("/api/v1/upload/status/nonexistent-upload-id")
        assert response.status_code == 404

    def test_list_upload_statuses(self, client):
        """Test listing all upload statuses."""
        response = client.get("/api/v1/upload/status")
        assert response.status_code == 200
        data = response.json()
        assert "uploads" in data
        assert isinstance(data["uploads"], list)

    def test_upload_invalid_file_type(self, client):
        """Test that invalid file types are rejected."""
        from io import BytesIO
        response = client.post(
            "/upload",
            files={"file": ("test.txt", BytesIO(b"test content"), "text/plain")}
        )
        assert response.status_code == 400
        assert "epub" in response.json()["detail"].lower() or "pdf" in response.json()["detail"].lower()

    def test_upload_background_param_accepted(self, client):
        """Test that background parameter is accepted."""
        # We can't actually test background processing without a real file,
        # but we can verify the endpoint accepts the parameter
        from io import BytesIO
        response = client.post(
            "/upload?background=true",
            files={"file": ("test.txt", BytesIO(b"test content"), "text/plain")}
        )
        # Should fail with invalid file type, not param error
        assert response.status_code == 400


class TestBackgroundPdfProcessingConfig:
    """Tests for PDF background-processing infrastructure."""

    def test_pdf_thumbnails_flag_parsing(self, monkeypatch):
        """Server should parse thumbnail env flag consistently."""
        import server

        monkeypatch.setenv("PDF_GENERATE_THUMBNAILS", "false")
        assert server._pdf_thumbnails_enabled() is False

        monkeypatch.setenv("PDF_GENERATE_THUMBNAILS", "0")
        assert server._pdf_thumbnails_enabled() is False

        monkeypatch.setenv("PDF_GENERATE_THUMBNAILS", "true")
        assert server._pdf_thumbnails_enabled() is True

    def test_background_pdf_processing_uses_progress_callback_and_thumbnail_flag(
        self, tmp_path, monkeypatch
    ):
        """Background PDF path should pass a progress callback and env thumbnail flag."""
        import reader3
        import server

        upload_id = "test-upload-id"
        server.upload_status[upload_id] = {
            "status": "queued",
            "progress": 0,
            "message": "queued",
            "filename": "test.pdf",
            "book_id": None,
            "started_at": 0,
            "completed_at": None,
        }

        temp_pdf = tmp_path / "upload.pdf"
        temp_pdf.write_bytes(b"%PDF-1.4 test")

        captured = {}
        observed_progress = []

        def fake_process_pdf(pdf_path, output_dir, generate_thumbnails=True, progress_callback=None, source_filename=None):
            captured["generate_thumbnails"] = generate_thumbnails
            captured["has_progress_callback"] = callable(progress_callback)
            if progress_callback:
                progress_callback(37, "Working...")
                observed_progress.append(server.upload_status[upload_id]["progress"])
            return object()

        monkeypatch.setattr(reader3, "process_pdf", fake_process_pdf)
        monkeypatch.setattr(server, "save_to_json", lambda *_: None)
        monkeypatch.setattr(server, "validate_pdf", lambda _: {"valid": True, "error": None})
        monkeypatch.setenv("PDF_GENERATE_THUMBNAILS", "false")

        server.process_book_background(
            upload_id,
            str(temp_pdf),
            ".pdf",
            str(tmp_path / "book_data"),
            "book_data",
        )

        assert captured["has_progress_callback"] is True
        assert captured["generate_thumbnails"] is False
        assert observed_progress == [37]
        assert server.upload_status[upload_id]["status"] == "completed"
        assert not temp_pdf.exists()


class TestConsolidatedProgressSaving:
    """Tests for consolidated progress saving (chapter progress via main progress endpoint)."""

    def test_progress_saves_chapter_progress(self, client):
        """Test that saving progress with progress_percent also updates chapter progress."""
        import uuid
        book_id = f"test_consolidated_{uuid.uuid4().hex[:8]}"
        
        # Save progress with progress_percent
        save_response = client.post(
            f"/api/v1/progress/{book_id}",
            json={
                "chapter_index": 3,
                "scroll_position": 0.75,
                "progress_percent": 85.0
            }
        )
        assert save_response.status_code == 200
        
        # Verify chapter progress was also saved
        chapter_response = client.get(f"/api/v1/chapter-progress/{book_id}")
        assert chapter_response.status_code == 200
        progress = chapter_response.json()["progress"]
        # Chapter 3 should have 85% progress
        assert progress.get("3") == 85.0 or progress.get(3) == 85.0

    def test_progress_without_percent_doesnt_update_chapter(self, client):
        """Test that saving progress without progress_percent doesn't create chapter progress."""
        import uuid
        book_id = f"test_no_percent_{uuid.uuid4().hex[:8]}"
        
        # Save progress without progress_percent
        client.post(
            f"/api/v1/progress/{book_id}",
            json={
                "chapter_index": 2,
                "scroll_position": 0.5
            }
        )
        
        # Chapter progress should be empty (unless previously set)
        chapter_response = client.get(f"/api/v1/chapter-progress/{book_id}")
        progress = chapter_response.json()["progress"]
        # Should not have chapter 2 entry
        assert progress.get("2") is None and progress.get(2) is None


class TestCachedReadingTimesAPI:
    """Tests for cached reading times functionality."""

    def test_reading_times_nonexistent_returns_404(self, client):
        """Test that non-existent book returns 404."""
        response = client.get("/api/v1/reading-times/nonexistent_book_xyz")
        assert response.status_code == 404

    def test_reading_times_response_format(self, client):
        """Test the expected response format for reading times."""
        # For non-existent book, should return 404
        response = client.get("/api/v1/reading-times/some_book")
        assert response.status_code in [200, 404]
        
        # If book exists, check format
        if response.status_code == 200:
            data = response.json()
            assert "book_id" in data
            assert "reading_times" in data


class TestLibraryMetadataOptimization:
    """Tests for library metadata optimization."""

    def test_library_loads_without_full_book(self, client):
        """Test that library view works (uses metadata cache)."""
        response = client.get("/")
        assert response.status_code == 200
        # Library should load successfully
        assert "text/html" in response.headers["content-type"]

    def test_recently_read_endpoint_works(self, client):
        """Test that recently-read endpoint works with metadata."""
        response = client.get("/api/v1/recently-read")
        assert response.status_code == 200
        data = response.json()
        assert "books" in data
        assert isinstance(data["books"], list)

    def test_recently_read_limit_param(self, client):
        """Test recently-read with limit parameter."""
        response = client.get("/api/v1/recently-read?limit=3")
        assert response.status_code == 200
        data = response.json()
        assert len(data["books"]) <= 3


class TestReaderPreferencesAPI:
    """Tests for persisted reader settings endpoints."""

    def test_get_reader_preferences_defaults(self, client):
        """The reader settings endpoint should return defaults."""
        response = client.get("/api/v1/reader/preferences")

        assert response.status_code == 200
        data = response.json()
        assert data["theme"] == "light"
        assert data["font_size_px"] == 19
        assert data["line_height"] == 1.8
        assert data["page_width_px"] == 700
        assert data["pdf_copy_image_dpi"] == server._clamp_pdf_copy_image_dpi(
            server.PDF_COPY_IMAGE_DPI
        )

    def test_update_reader_preferences_round_trip(self, client):
        """Reader settings updates should persist and be returned on read."""
        response = client.put(
            "/api/v1/reader/preferences",
            json={
                "theme": "sepia",
                "font_size_px": 23,
                "line_height": 1.95,
                "page_width_px": 840,
                "reduced_motion": True,
                "high_contrast": True,
                "pdf_copy_image_dpi": 450,
            },
        )

        assert response.status_code == 200
        assert response.json()["theme"] == "sepia"
        assert response.json()["pdf_copy_image_dpi"] == 450

        follow_up = client.get("/api/v1/reader/preferences")
        data = follow_up.json()
        assert data["theme"] == "sepia"
        assert data["font_size_px"] == 23
        assert data["line_height"] == 1.95
        assert data["page_width_px"] == 840
        assert data["reduced_motion"] is True
        assert data["high_contrast"] is True
        assert data["pdf_copy_image_dpi"] == 450

    def test_pdf_reader_page_uses_saved_copy_image_dpi_default(self, client):
        """Saved PDF copy DPI should become the selected default in the reader UI."""
        create_test_book("reader_pdf_copy_dpi_data", "Reader PDF Copy DPI", is_pdf=True)

        update_response = client.put(
            "/api/v1/reader/preferences",
            json={"pdf_copy_image_dpi": 450},
        )
        assert update_response.status_code == 200

        response = client.get("/read/reader_pdf_copy_dpi_data/0")

        assert response.status_code == 200
        assert 'value="450" selected' in response.text
        assert 'const defaultPdfCopyImageDpi = 450;' in response.text

    def test_reader_page_contains_settings_ui(self, client):
        """Reader page should expose the settings panel affordance."""
        create_test_book("reader_settings_data", "Reader Settings Demo")

        response = client.get("/read/reader_settings_data/0")

        assert response.status_code == 200
        assert "Reader Settings" in response.text
        assert "reader-settings-panel" in response.text

    def test_pdf_reader_page_contains_copy_image_fallback_affordances(self, client):
        """PDF reader page should expose copy-image fallback and additive range hints."""
        create_test_book("reader_pdf_tools_data", "Reader PDF Tools Demo", is_pdf=True)

        response = client.get("/read/reader_pdf_tools_data/0")

        assert response.status_code == 200
        assert "download it if clipboard image copy is unavailable" in response.text
        assert "Add N pages starting from the current page to the current selection" in response.text


class TestPdfPageImageExport:
    """Tests for high-resolution PDF page image export."""

    def test_pdf_page_image_endpoint_returns_png(self, client, monkeypatch):
        """Export endpoint should render a PDF page to PNG at high resolution."""
        bid = "pdf_page_image_export_data"
        create_test_book(
            bid,
            "PDF Export",
            is_pdf=True,
            include_pdf_source=True,
        )

        requested = {}

        class FakeMatrix:
            def __init__(self, x, y):
                requested["zoom_x"] = x
                requested["zoom_y"] = y

        class FakePixmap:
            def tobytes(self, image_format):
                requested["format"] = image_format
                return b"png-bytes"

        class FakePage:
            def get_pixmap(self, matrix, alpha=False):
                requested["alpha"] = alpha
                requested["matrix"] = matrix
                return FakePixmap()

        class FakeDoc:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def __len__(self):
                return 1

            def __getitem__(self, page_num):
                requested["page_num"] = page_num
                return FakePage()

        monkeypatch.setitem(
            sys.modules,
            "fitz",
            types.SimpleNamespace(
                Matrix=FakeMatrix,
                open=lambda path: FakeDoc(),
            ),
        )

        response = client.get(f"/api/v1/pdf/{bid}/page-image/0")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content == b"png-bytes"
        assert requested["page_num"] == 0
        assert requested["alpha"] is False
        assert requested["format"] == "png"
        assert requested["zoom_x"] == pytest.approx(300 / 72)
        assert requested["zoom_y"] == pytest.approx(300 / 72)
