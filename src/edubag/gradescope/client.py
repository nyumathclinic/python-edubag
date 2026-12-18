"""Module to automate interactions with the Gradescope platform."""

import asyncio
import json
import os
import re
import shutil
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable, Collection, TypeVar
from urllib.parse import urljoin

import platformdirs
from dotenv import load_dotenv
from loguru import logger
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, expect, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from edubag.albert.term import Term
from edubag.clients import LMSClient
from edubag.gradescope.setup import (
    ExamConfig,
    assignments_titled,
    container_of,
    create_exam_assignment,
    create_version_set,
    delete_assignment,
    delete_assignment_container,
    find_rows,
    import_assignment_rubric,
    outline_from_page,
    read_outline_page,
    read_student_visibility,
    save_outline,
    set_student_visibility,
)

T = TypeVar("T")


def _run_sync_in_thread(func: Callable[..., T], *args, **kwargs) -> T:
    """Run sync Playwright code in a dedicated worker thread.

    Python 3.13 can surface event-loop ownership edge cases where checking only
    ``get_running_loop`` is insufficient. Always dispatching to a fresh thread
    with an isolated event loop avoids those ambiguities.
    """
    result_container: list = []
    exception_container: list = []

    def thread_wrapper() -> None:
        # Give this thread a fresh, isolated event loop.
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            result_container.append(func(*args, **kwargs))
        except Exception as exc:
            exception_container.append(exc)
        finally:
            new_loop.close()
            asyncio.set_event_loop(None)

    thread = threading.Thread(target=thread_wrapper, daemon=False)
    thread.start()
    thread.join()

    if exception_container:
        raise exception_container[0]
    return result_container[0]


AUTH_EXPIRED_MESSAGE = "Authentication session expired"


def _is_auth_expired(exc: BaseException) -> bool:
    """Whether ``exc`` reports an expired login, as opposed to any other failure.

    Retry loops must re-authenticate only on this: re-authenticating deletes the saved
    auth state, so doing it after an ordinary page error logs the user out (and a
    headless login then hangs waiting for credentials).
    """
    return AUTH_EXPIRED_MESSAGE in str(exc)


# Values of the settings form's "Submission Type" radio.
SUBMISSION_TYPE_LABELS = {"image": "Problem Set (variable length)", "pdf": "Exam/Quiz (templated, fixed length)"}

REGION_WARNING = (
    "its question regions may no longer line up with the new PDF; "
    "check them on the Edit Outline page"
)


def template_has_regions(submission_type: str | None) -> bool:
    """Whether an assignment's outline has question regions drawn on its template.

    Variable-length assignments ("image", Gradescope's Problem Set) have none.
    Templated ones ("pdf", Exam/Quiz) do, and so does anything unrecognized, to
    be safe.
    """
    return submission_type != "image"


def find_assignment_id(table_data: list[dict], name: str) -> str:
    """Find an assignment's ID by title in an Assignments page's ``table_data``.

    Titles are compared ignoring case and surrounding or repeated whitespace.

    Raises:
        LookupError: If no assignment, or more than one, has that title.
    """

    def normalize(title: str) -> str:
        return " ".join(str(title).split()).casefold()

    assignments = [e for e in table_data if e.get("type") == "assignment" and e.get("url")]
    matches = [e for e in assignments if normalize(e.get("title", "")) == normalize(name)]
    if not matches:
        titles = ", ".join(f"'{e.get('title')}'" for e in assignments) or "none"
        raise LookupError(f"No assignment titled '{name}'. Assignments in this course: {titles}")
    if len(matches) > 1:
        ids = ", ".join(e["url"].rstrip("/").rsplit("/", 1)[-1] for e in matches)
        raise LookupError(f"More than one assignment is titled '{name}' (IDs {ids}); use an ID instead")
    return matches[0]["url"].rstrip("/").rsplit("/", 1)[-1]


def validate_pdf(pdf_path: Path) -> Path:
    """Check that a path is an existing PDF file."""
    pdf_path = Path(pdf_path)
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    if pdf_path.suffix.lower() != ".pdf":
        raise ValueError(f"Not a .pdf file: {pdf_path}")
    with pdf_path.open("rb") as f:
        if f.read(4) != b"%PDF":
            raise ValueError(f"File does not look like a PDF: {pdf_path}")
    return pdf_path


class GradescopeClient(LMSClient):
    """Client to interact with the Gradescope platform.

    This client provides automated browser-based interactions with Gradescope
    for managing rosters, downloading assignments, syncing with LMS, and other
    course management tasks.

    Note on headless parameter:
        Methods that accept `headless` parameter default to:
        - `False` for `authenticate()` - interactive login may require manual steps
        - `True` for other operations - automated operations benefit from headless mode
    """

    base_url = "https://gradescope.com"

    @staticmethod
    def _default_auth_state_path() -> Path:
        """Get the platform-appropriate default path for the auth state file."""
        cache_dir = Path(platformdirs.user_cache_dir("edubag", "NYU"))
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir / "gradescope_auth.json"

    def __init__(self, base_url: str | None = None, auth_state_path: Path | None = None):
        """Initializes the GradescopeClient."""
        if base_url is not None:
            self.base_url = base_url
        if auth_state_path is not None:
            self.auth_state_path = auth_state_path
        else:
            self.auth_state_path = self._default_auth_state_path()

    def authenticate(
        self,
        username: str | None = None,
        password: str | None = None,
        headless: bool = False,
    ) -> None:
        """Log into Gradescope and save the authentication state.

        Args:
            username (str | None): NetID to log in with. If None, user must enter manually in browser.
            password (str | None): Password for login. If None, user must enter manually in browser.
            headless (bool): Whether to run the browser in headless mode. Headless mode requires username and password.

        Raises:
            RuntimeError: If authentication fails.
        """
        # Load environment variables from .env file
        load_dotenv()

        # Try to get username and password from environment if not provided
        if username is None:
            username = os.getenv("GRADESCOPE_USERNAME")
        if password is None:
            password = os.getenv("GRADESCOPE_PASSWORD")

        # If username or password are not specified, browser must not be headless
        if username is None or password is None:
            headless = False

        def _do_authenticate() -> None:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context()
                page = context.new_page()

                page.goto(self.base_url)

                # Wait for page to load
                page.wait_for_load_state("domcontentloaded", timeout=10000)

                # Click the "Log In" button
                page.get_by_role("button", name="Log In").click()

                # Wait for login form to appear
                page.get_by_role("textbox", name="Email").wait_for(state="visible", timeout=10000)

                if username is not None:
                    page.get_by_role("textbox", name="Email").fill(username)
                    if password is not None:
                        page.get_by_role("textbox", name="Password").fill(password)
                        page.locator("#session_remember_me_label").click()
                        page.get_by_role("button", name="Log In").click()
                    else:
                        page.get_by_role("textbox", name="Email").click()
                        print("Please enter your password in the browser window.")
                else:
                    page.get_by_role("textbox", name="Password").click()
                    print("Please enter your username and password in the browser window.")

                # Wait for successful login (redirect to dashboard or account page)
                page.wait_for_url("**/account", timeout=60000)

                context.storage_state(path=self.auth_state_path)
                logger.debug(f"Authentication state saved at {self.auth_state_path}")

                browser.close()

        _run_sync_in_thread(_do_authenticate)

    def sync_roster(self, course: str, notify: bool = True, headless: bool = True) -> None:
        """Synchronize the course roster with the linked LMS.

        Args:
            course: Gradescope course ID or URL to the course home page
            notify: notify added users
            headless: Whether to run the browser in headless mode

        Raises:
            RuntimeError: If sync fails or authentication session expired.
        """
        def _do_sync_roster() -> None:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path)
                page = context.new_page()

                # Navigate to the course page
                # Determine if course is a full URL or just an ID
                if course.startswith("http://") or course.startswith("https://"):
                    course_url = course
                else:
                    course_url = f"{self.base_url}/courses/{course}"
                page.goto(course_url)

                # Check if we need to re-login
                if "login" in page.url:
                    browser.close()
                    raise RuntimeError("Authentication session expired. Please re-authenticate.")

                try:
                    # Navigate to Roster page
                    page.get_by_role("link", name="Roster").click()
                    page.wait_for_load_state("networkidle")

                    # Try to click "More" button if it exists
                    more_button = page.locator(".js-toggleActionBarCollapsedMenu")
                    if more_button.count() > 0:
                        more_button.click()
                        page.wait_for_load_state("networkidle")

                    # Click the Sync button (using inexact match on "Sync")
                    # It has class js-openSyncLTIv1p3RosterModal
                    page.get_by_role("button", name="Sync", exact=False).first.click()
                    page.wait_for_load_state("networkidle")

                    # Handle the notification checkbox
                    sync_dialog = page.get_by_label("Sync with NYU Brightspace")
                    notify_checkbox = sync_dialog.get_by_text("Let new users know that they")

                    # Check the current state and update if needed
                    is_checked = notify_checkbox.is_checked()
                    if notify != is_checked:
                        notify_checkbox.click()

                    # Click the "Sync Roster" button
                    page.get_by_role("button", name="Sync Roster").click()

                    # Wait until the dialog disappears
                    page.get_by_role("button", name="Sync Roster").wait_for(state="detached", timeout=60000)

                    # Check for flash message alert
                    flash_alert = page.locator(".alert.alert-flashMessage.alert-success span").first
                    if flash_alert.count() > 0:
                        message = flash_alert.text_content()
                        logger.info(message)
                    else:
                        logger.info("Roster sync succeeded with no changes.")

                    browser.close()

                except Exception as e:
                    browser.close()
                    raise RuntimeError(f"Error during roster sync: {e}") from e

        _run_sync_in_thread(_do_sync_roster)

    def _save_roster_session(
        self,
        course: str,
        save_dir: Path | None = None,
        headless: bool = True,
    ) -> Path:
        """Internal method to save roster in a single browser session.

        Raises RuntimeError if authentication has expired.
        """
        def _do() -> Path:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path, accept_downloads=True)
                page = context.new_page()

                # Navigate to the course page
                # Determine if course is a full URL or just an ID
                if course.startswith("http://") or course.startswith("https://"):
                    course_url = course
                else:
                    course_url = f"{self.base_url}/courses/{course}"

                # Navigate to the memberships (roster) page
                roster_url = course_url.rstrip("/") + "/memberships"
                page.goto(roster_url)

                # Check if we need to re-login
                if "login" in page.url:
                    logger.error("Authentication session expired. Please re-authenticate.")
                    browser.close()
                    raise RuntimeError("Authentication session expired.")

                # Wait for page to load
                page.wait_for_load_state("domcontentloaded", timeout=10000)

                # Find the download roster link
                # It's an <a> element with href ending with "memberships.csv"
                download_link = page.locator('a[href$="/memberships.csv"]').first

                # Wait for the download link to be attached to the DOM
                download_link.wait_for(state="attached", timeout=10000)

                # Check if the download link is visible
                if not download_link.is_visible():
                    logger.debug("Download link is hidden, clicking 'More' button first")
                    # Click the "More" button to reveal hidden actions
                    more_button = page.locator(".js-toggleActionBarCollapsedMenu")
                    if more_button.count() > 0:
                        more_button.click()
                        # Give the UI a moment to update
                        time.sleep(0.5)
                    else:
                        logger.warning("'More' button not found")

                # Set up download expectation and click the link using JavaScript
                # This bypasses all visibility checks
                with page.expect_download() as download_info:
                    download_link.evaluate("element => element.click()")
                download = download_info.value

                # Save the download
                if save_dir is not None:
                    save_dir.mkdir(parents=True, exist_ok=True)
                    download_file_path = save_dir / download.suggested_filename
                else:
                    download_file_path = Path(download.suggested_filename)

                logger.info(f"Downloading roster to {download_file_path}")
                download.save_as(download_file_path)

                browser.close()
                return download_file_path

        return _run_sync_in_thread(_do)

    def save_roster(
        self,
        course: str,
        save_dir: Path | None = None,
        headless: bool = True,
    ) -> list[Path]:
        """Fetch and save the roster for a class on Gradescope.

        Args:
          * course: Gradescope course ID or URL to the course home page
          * save_dir: target directory of the saved roster file (default: current working directory)
          * headless (bool): Whether to run the browser in headless mode.

        Returns:
            list[Path]: list containing path to the saved roster file
            
        Raises:
            RuntimeError: If roster download fails or authentication expired.
        """
        # Ensure authentication state exists; trigger a login flow if missing
        if not self.auth_state_path.exists():
            logger.warning(f"Auth state file not found at {self.auth_state_path}. Running authentication...")
            self.authenticate(headless=headless)

        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                result_path = self._save_roster_session(course, save_dir, headless)
                return [result_path]
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(headless=headless)
                    continue
                else:
                    logger.error(f"RuntimeError: {e}")
                    raise
        return []

    def _extract_course_details(self, page: Page) -> dict:
        """Extract course details from a Gradescope course page.

        Args:
            page: The Playwright page object for the course home page.

        Returns:
            Dictionary with course detail information.
        """
        course_details = {}

        # Extract course number from the h1.courseHeader--title
        course_number_element = page.locator("h1.courseHeader--title")
        if course_number_element.count() > 0:
            text = course_number_element.text_content()
            if text:
                course_details["course_number"] = text.strip()

        # Extract course name from the sidebar subtitle (format: "MATH-UA 122.006 Calculus II, Spring 2026")
        sidebar_subtitle = page.locator("div.sidebar--subtitle")
        if sidebar_subtitle.count() > 0:
            subtitle_text = sidebar_subtitle.text_content()
            if subtitle_text:
                course_details["course_name"] = subtitle_text.strip()

        # Extract Course ID from div.courseHeader--courseID
        course_id_element = page.locator("div.courseHeader--courseID")
        if course_id_element.count() > 0:
            course_id_text = course_id_element.text_content()
            if course_id_text:
                course_id_text = course_id_text.strip()
                # Extract just the number from "Course ID: 1227665"
                course_id_match = re.search(r"(\d+)", course_id_text)
                if course_id_match:
                    course_details["course_id"] = course_id_match.group(1)

        # Extract instructors from the sidebar roster (aria-label="Instructor: ...")
        instructor_items = page.locator("li[aria-label^='Instructor:']")
        if instructor_items.count() > 0:
            instructors = []
            for item in instructor_items.all():
                aria_label = item.get_attribute("aria-label")
                # Extract name from "Instructor: Name" format
                if aria_label and aria_label.startswith("Instructor:"):
                    name = aria_label.replace("Instructor:", "").strip()
                    instructors.append(name)
            if instructors:
                course_details["instructors"] = instructors

        # Navigate to the course edit page to extract LMS resource information
        edit_url = page.url.rstrip("/") + "/edit"
        page.goto(edit_url)
        page.wait_for_load_state("domcontentloaded", timeout=10000)

        # Extract LMS resource information from the edit page
        lms_resource = page.locator("div.lmsResource[data-lms-id]")
        if lms_resource.count() > 0:
            lms_id = lms_resource.get_attribute("data-lms-id")
            if lms_id:
                course_details["lms_course_id"] = lms_id
            
            lms_text = lms_resource.text_content()
            if lms_text and "Linked to:" in lms_text:
                lms_name = lms_text.split("Linked to:", 1)[1].strip()
                course_details["lms_course_name"] = lms_name

        return course_details

    def _fetch_class_details_session(
        self,
        course_name: str,
        term: str | Term,
        headless: bool = True,
    ) -> list[dict]:
        """Internal method to fetch class details in a single browser session.

        Raises RuntimeError if authentication has expired.
        """
        def _do() -> list[dict]:
            result = []
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path)
                page = context.new_page()

                page.goto(self.base_url)
                if "login" in page.url:
                    browser.close()
                    raise RuntimeError("Authentication session expired.")

                # Wait for the course list to load
                page.wait_for_load_state("networkidle")

                # Convert term to string representation (e.g., "FALL 2025")
                term_str = str(term)

                # Find all term divs and filter for the exact one we want
                term_divs = page.locator("div.courseList--term")
                term_count = term_divs.count()
                matching_term_index = -1

                # Find the term div that contains our term string
                for i in range(term_count):
                    term_div = term_divs.nth(i)
                    term_text = term_div.text_content()
                    if term_text and term_str in term_text:
                        matching_term_index = i
                        break

                if matching_term_index == -1:
                    logger.warning(f"Term '{term_str}' not found on page")
                    browser.close()
                    return result

                # Get all coursesForTerm containers and find the one after our matching term
                courses_for_term_divs = page.locator("div.courseList--coursesForTerm")
                courses_for_term_count = courses_for_term_divs.count()

                # The courses container should be at the same index as the term (terms and containers alternate)
                if matching_term_index < courses_for_term_count:
                    courses_container = courses_for_term_divs.nth(matching_term_index)
                else:
                    logger.warning(
                        f"Courses container index {matching_term_index} out of range (only {courses_for_term_count} containers)"
                    )
                    browser.close()
                    return result

                if courses_container.count() == 0:
                    logger.warning(f"No courses found for term '{term_str}'")
                    browser.close()
                    return result

                # Normalize whitespace in course name (handle line breaks, multiple spaces, etc.)
                normalized_course_name = re.sub(r"\s+", " ", course_name).strip()

                # Build a regex once for reuse with locator filters
                course_regex = re.compile(re.escape(normalized_course_name), re.IGNORECASE)
                logger.debug(f"Looking for course matching regex: {course_regex.pattern}")

                # Locate matching course boxes via Playwright locator filters
                course_boxes = courses_container.locator("a.courseBox")
                by_name = course_boxes.filter(has=page.locator("div.courseBox--name", has_text=course_regex))
                # Fallback: match on any text inside the course box
                by_box_text = course_boxes.filter(has_text=course_regex)

                # Combine matches using Playwright's locator union
                matching_courses = by_name.or_(by_box_text).all()
                logger.debug(f"Found {len(matching_courses)} matching course boxes")

                # Now visit each matching course and extract details
                for course_link in matching_courses:
                    course_url = course_link.get_attribute("href")
                    if course_url:
                        # Validate and construct the full URL safely
                        # Ensure course_url is a relative path starting with /
                        if not course_url.startswith("/"):
                            logger.warning(f"Skipping invalid course URL: {course_url}")
                            continue

                        # Navigate to the course page
                        full_url = f"{self.base_url}{course_url}"
                        page.goto(full_url)
                        page.wait_for_load_state("networkidle")

                        # Extract course details
                        course_details = self._extract_course_details(page)
                        result.append(course_details)
                        logger.info(f"Extracted details for course: {course_details.get('course_name', 'Unknown')}")

                        # Go back to the home page for the next iteration
                        page.goto(self.base_url)
                        page.wait_for_load_state("networkidle")

                browser.close()
                return result

        return _run_sync_in_thread(_do)

    def _fetch_class_details_by_id_session(
        self,
        course_ids: list[str],
        headless: bool = True,
    ) -> list[dict]:
        """Fetch class details by visiting each course page directly.

        Unlike name matching on the dashboard, this is unaffected by course
        renames. Courses that can't be opened are skipped with a warning.

        Raises RuntimeError if authentication has expired.
        """
        def _do() -> list[dict]:
            result = []
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path)
                page = context.new_page()
                try:
                    for course_id in course_ids:
                        page.goto(f"{self.base_url}/courses/{course_id}")
                        if "login" in page.url:
                            raise RuntimeError("Authentication session expired.")
                        page.wait_for_load_state("networkidle")
                        if page.locator("div.courseHeader--courseID").count() == 0:
                            logger.warning(
                                f"Could not open Gradescope course {course_id} (landed on {page.url}); skipping"
                            )
                            continue
                        course_details = self._extract_course_details(page)
                        course_details.setdefault("course_id", str(course_id))
                        result.append(course_details)
                        logger.info(
                            f"Extracted details for course {course_id}: "
                            f"{course_details.get('course_name', 'Unknown')}"
                        )
                finally:
                    browser.close()
            return result

        return _run_sync_in_thread(_do)

    def fetch_class_details(
        self,
        course_name: str | None = None,
        term: str | Term | None = None,
        username: str | None = None,
        password: str | None = None,
        headless: bool = True,
        output: Path | None = None,
        course_ids: list[str] | None = None,
    ) -> list[dict]:
        """Fetch class details for a course offering and optionally save.

        Courses are found either by ID (``course_ids``, preferred: robust to
        renames) or by matching ``course_name`` on the dashboard under ``term``.

        Args:
          * course_name (str | None): The name of the course. Ignored if course_ids is given.
          * term (str | Term | None): The term of the course. Ignored if course_ids is given.
          * username (str | None): NetID to log in with. If None, user must enter manually.
          * password (str | None): Password for login. If None, user must enter manually.
          * headless (bool): Whether to run the browser in headless mode.
          * output (Path | None): Path to save the output JSON. If None, doesn't save.
          * course_ids (list[str] | None): Gradescope course IDs to visit directly.

        Returns:
            list[dict]: List of dictionaries with class details.
        """
        if not course_ids and (course_name is None or term is None):
            raise ValueError("Pass course_ids, or both course_name and term.")
        # Check if authentication state exists; if not, authenticate first
        if not self.auth_state_path.exists():
            logger.warning(f"Auth state file not found at {self.auth_state_path}. Running authentication...")
            self.authenticate(username=username, password=password, headless=headless)

        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                if course_ids:
                    result = self._fetch_class_details_by_id_session(list(course_ids), headless)
                else:
                    result = self._fetch_class_details_session(course_name, term, headless)

                # Save to output if specified
                if output is not None:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    with output.open("w") as f:
                        json.dump(result, f, indent=2)
                    logger.info(f"Class details saved to {output}")

                return result
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(username=username, password=password, headless=headless)
                else:
                    logger.error(f"RuntimeError: {e}")
                    raise
        return []

    def _save_download_session(
        self,
        url: str,
        save_dir: Path | None = None,
        headless: bool = True,
    ) -> Path:
        """Internal: navigate to a download URL in a single browser session and save the file.

        Args:
            url: Fully-qualified URL that responds with a file download.
            save_dir: Directory to save the file into. Defaults to the current directory.
            headless: Whether to run the browser headless.

        Returns:
            Path to the saved file.

        Raises:
            RuntimeError: If authentication has expired or the download fails.
        """
        def _do() -> Path:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(
                    storage_state=self.auth_state_path, accept_downloads=True
                )
                page = context.new_page()

                # Verify auth by doing a lightweight pre-check on the base URL
                page.goto(self.base_url)
                page.wait_for_load_state("domcontentloaded", timeout=10000)
                if "login" in page.url:
                    browser.close()
                    raise RuntimeError("Authentication session expired. Please re-authenticate.")

                try:
                    return self._download_in_page(page, url, save_dir)
                finally:
                    browser.close()

        return _run_sync_in_thread(_do)

    @staticmethod
    def _download_in_page(
        page: Page, url: str, save_dir: Path | None = None, filename: str | None = None
    ) -> Path:
        """Navigate an authenticated page to a download URL and save the file.

        The file is saved as ``filename``, or by default under the name the server suggests.

        Raises:
            RuntimeError: If authentication has expired or no download starts.
        """
        try:
            with page.expect_download(timeout=60000) as download_info:
                # Direct navigation to file endpoints can throw browser-level
                # navigation errors even when the download succeeds.
                try:
                    page.goto(url)
                except PlaywrightError as exc:
                    msg = str(exc)
                    if "Download is starting" not in msg and "ERR_ABORTED" not in msg:
                        raise
            download = download_info.value
        except PlaywrightTimeoutError as exc:
            # No download event was observed. If we were redirected, auth likely expired.
            if "login" in page.url:
                raise RuntimeError("Authentication session expired. Please re-authenticate.") from exc
            raise RuntimeError(f"Timed out waiting for download event at {url}") from exc

        filename = filename or download.suggested_filename
        if save_dir is not None:
            save_dir.mkdir(parents=True, exist_ok=True)
            download_file_path = save_dir / filename
        else:
            download_file_path = Path(filename)

        logger.info(f"Saving {download.suggested_filename} to {download_file_path}")
        download.save_as(download_file_path)
        return download_file_path

    def _download_with_retry(
        self,
        url: str,
        save_dir: Path | None = None,
        headless: bool = True,
    ) -> list[Path]:
        """Download a URL, re-authenticating once on session expiry.

        Args:
            url: Fully-qualified download URL.
            save_dir: Directory to save the file into.
            headless: Whether to run the browser headless.

        Returns:
            List containing the path to the saved file.
        """
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(headless=headless)

        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                result_path = self._save_download_session(url, save_dir, headless)
                return [result_path]
            except RuntimeError as e:
                if attempt < max_retries:
                    if _is_auth_expired(e):
                        logger.warning(f"RuntimeError: {e} Re-authenticating...")
                        if self.auth_state_path.exists():
                            self.auth_state_path.unlink()
                        self.authenticate(headless=headless)
                        continue
                    raise
                else:
                    logger.error(f"RuntimeError: {e}")
                    raise
        return []

    def save_assignment_scores(
        self,
        course: str,
        assignment: str,
        save_dir: Path | None = None,
        headless: bool = True,
    ) -> list[Path]:
        """Download the scores CSV for a Gradescope assignment.

        Args:
            course: Gradescope course ID.
            assignment: Gradescope assignment ID.
            save_dir: Directory to save the file into. Defaults to the current directory.
            headless: Whether to run the browser in headless mode.

        Returns:
            list[Path]: List containing the path to the saved scores CSV file.

        Raises:
            RuntimeError: If the download fails or authentication expired.
        """
        url = f"{self.base_url}/courses/{course}/assignments/{assignment}/scores.csv"
        logger.debug(f"Downloading assignment scores from {url}")
        return self._download_with_retry(url, save_dir, headless)

    def save_assignment_container_scores(
        self,
        course: str,
        assignment_container: str,
        save_dir: Path | None = None,
        headless: bool = True,
    ) -> list[Path]:
        """Download the versioned scores zip for a Gradescope assignment container.

        Args:
            course: Gradescope course ID.
            assignment_container: Gradescope assignment container ID.
            save_dir: Directory to save the file into. Defaults to the current directory.
            headless: Whether to run the browser in headless mode.

        Returns:
            list[Path]: List containing the path to the saved zip file.

        Raises:
            RuntimeError: If the download fails or authentication expired.
        """
        url = (
            f"{self.base_url}/courses/{course}/assignment_containers/"
            f"{assignment_container}/scores/csv.zip"
        )
        logger.debug(f"Downloading assignment container scores from {url}")
        return self._download_with_retry(url, save_dir, headless)

    def _with_reauth(
        self,
        session: Callable[[], T],
        headless: bool,
        username: str | None = None,
        password: str | None = None,
    ) -> T:
        """Run a browser session, re-authenticating once if the saved session has expired."""
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(username=username, password=password, headless=headless)
        try:
            return session()
        except RuntimeError as e:
            if not _is_auth_expired(e):
                raise
            logger.warning(f"RuntimeError: {e} Re-authenticating...")
            if self.auth_state_path.exists():
                self.auth_state_path.unlink()
            self.authenticate(username=username, password=password, headless=headless)
            return session()

    @staticmethod
    def container_versions(table_data: list[dict], container: str) -> list[dict]:
        """The version assignments of an assignment container, from Assignments ``table_data``.

        Returns:
            list[dict]: One entry per version, in Gradescope's order, with ``id`` (assignment
                ID), ``title``, ``version_name``, ``num_active_submissions`` and
                ``grading_progress``.
        """
        versions = [
            e
            for e in table_data
            if e.get("type") == "assignment" and str(e.get("container_id")) == str(container)
        ]
        versions.sort(key=lambda e: (e.get("version_index") is None, e.get("version_index")))
        return [
            {
                "id": e["url"].rstrip("/").rsplit("/", 1)[-1],
                "title": e.get("title"),
                "version_name": e.get("version_name"),
                "num_active_submissions": e.get("num_active_submissions"),
                "grading_progress": e.get("grading_progress"),
            }
            for e in versions
        ]

    def list_container_versions(
        self, course: str, container: str, headless: bool = True
    ) -> list[dict]:
        """List the version assignments of an assignment container (version set).

        See ``container_versions`` for the fields of each entry.
        """
        return self.container_versions(self.list_assignments(course, headless), container)

    def _container_version_links(self, page: Page, course: str, container: str) -> list[tuple[str, str]]:
        """(assignment ID, link text) of each version of a container, from its Review Grades page.

        Unlike the Assignments table, this also lists the versions of bubble-sheet version sets.

        Raises:
            RuntimeError: If authentication has expired or the container has no versions.
        """
        page.goto(f"{self._course_url(course)}/assignment_containers/{container}/review_grades")
        page.wait_for_load_state("networkidle")
        if "login" in page.url:
            raise RuntimeError("Authentication session expired. Please re-authenticate.")
        links: list[tuple[str, str]] = []
        for link in page.locator('a[href$="/review_grades"]').all():
            match = re.search(r"/assignments/(\d+)/review_grades$", link.get_attribute("href") or "")
            if match is None or any(aid == match[1] for aid, _ in links):
                continue
            links.append((match[1], " ".join(link.inner_text().split())))
        if not links:
            raise RuntimeError(f"No versions found for assignment container {container}")
        return links

    def save_grading_snapshot(
        self,
        course: str,
        containers: list[str],
        save_dir: Path,
        scores: bool = True,
        headless: bool = True,
        username: str | None = None,
        password: str | None = None,
        evaluations: Collection[str] = (),
        assignments: Collection[str] = (),
    ) -> Path:
        """Save a snapshot of the grading of one or more assignment containers (version sets).

        In a single browser session: finds each container's versions (the version links on its
        Review Grades page, which unlike the Assignments table also lists bubble-sheet
        versions), reads each version's Grading Dashboard (per-question graded/total counts
        and graders), and, if ``scores``, downloads each version's scores CSV as
        ``<assignment id>_scores.csv``.

        Writes ``save_dir/dashboards.json``::

            {"course": ..., "fetched_at": ISO time,
             "containers": [{"id": ..., "title": ...,
                             "versions": [{"id", "title", "version_name",
                                           "num_active_submissions", "grading_progress",
                                           "scores_csv": file name or null,
                                           "evaluations_zip": file name or null,
                                           "dashboard": GradingDashboard assignment props}]}],
             "assignments": [same fields as a version, version_name null]}

        ``assignments`` are standalone assignments (not in any container) to snapshot the same
        way, e.g. an early sitting's multiple choice; ``evaluations`` may list them too.

        For the containers listed in ``evaluations``, each version's "Export Evaluations" zip
        (rubric items applied per question submission; see ``edubag.gradescope.evaluations``)
        is saved as ``<assignment id>_evaluations.zip``.

        ``version_name`` is the version's link text on the container page (e.g. "Version A");
        ``title``, ``num_active_submissions`` and ``grading_progress`` come from the
        Assignments table and are null for versions it does not list.

        ``username``/``password`` are used to log in again if the saved session has expired.

        Returns:
            Path to ``dashboards.json``.

        Raises:
            RuntimeError: If authentication has expired, or a container or dashboard is not found.
        """
        save_dir = Path(save_dir)

        def expired(page: Page) -> None:
            if "login" in page.url:
                raise RuntimeError("Authentication session expired. Please re-authenticate.")

        def _do() -> Path:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    context = browser.new_context(
                        storage_state=self.auth_state_path, accept_downloads=True
                    )
                    page = context.new_page()
                    page.goto(f"{self._course_url(course)}/assignments")
                    page.wait_for_load_state("networkidle")
                    expired(page)
                    table_data = self._read_assignments_table(page)
                    fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")

                    snapshot: dict = {
                        "course": str(course), "fetched_at": fetched_at, "containers": [], "assignments": []
                    }
                    wanted_evaluations = {str(c) for c in evaluations}

                    def fetch(version: dict, with_evaluations: bool) -> None:
                        """Add a version's dashboard, scores CSV and evaluations zip to it."""
                        page.goto(f"{self._assignment_url(course, version['id'])}/grade")
                        page.wait_for_load_state("networkidle")
                        expired(page)
                        dashboard = page.locator('[data-react-class="GradingDashboard"]')
                        if dashboard.count() == 0:
                            raise RuntimeError(f"No Grading Dashboard at {page.url}")
                        props = json.loads(dashboard.get_attribute("data-react-props") or "{}")
                        version["dashboard"] = props.get("presenter", {}).get("assignments", {}).get(version["id"])
                        if version["dashboard"] is None:
                            raise RuntimeError(f"Grading Dashboard at {page.url} has no data")
                        version["scores_csv"] = None
                        if scores:
                            version["scores_csv"] = self._download_in_page(
                                page,
                                f"{self._assignment_url(course, version['id'])}/scores.csv",
                                save_dir,
                                filename=f"{version['id']}_scores.csv",
                            ).name
                        version["evaluations_zip"] = None
                        if with_evaluations:
                            version["evaluations_zip"] = self._evaluations_export_in_page(
                                page, course, version["id"], save_dir
                            ).name

                    for container in containers:
                        entry = next(
                            (
                                e
                                for e in table_data
                                if e.get("type") == "assignment_container"
                                and str(e.get("id")).rsplit("_", 1)[-1] == str(container)
                            ),
                            None,
                        )
                        if entry is None:
                            raise RuntimeError(f"No assignment container {container} in course {course}")
                        listed = {v["id"]: v for v in self.container_versions(table_data, container)}

                        versions = []
                        for aid, link_text in self._container_version_links(page, course, container):
                            version = {
                                "id": aid,
                                "title": None,
                                "num_active_submissions": None,
                                "grading_progress": None,
                                **listed.get(aid, {}),
                            }
                            version["version_name"] = link_text or version.get("version_name")
                            versions.append(version)

                        for version in versions:
                            fetch(version, str(container) in wanted_evaluations)
                        snapshot["containers"].append(
                            {"id": str(container), "title": entry.get("title"), "versions": versions}
                        )
                    for assignment in assignments:
                        entry = next(
                            (
                                e
                                for e in table_data
                                if e.get("type") == "assignment"
                                and str(e.get("url", "")).rstrip("/").rsplit("/", 1)[-1] == str(assignment)
                            ),
                            None,
                        )
                        if entry is None:
                            raise RuntimeError(f"No assignment {assignment} in course {course}")
                        version = {
                            "id": str(assignment),
                            "title": entry.get("title"),
                            "version_name": None,
                            "num_active_submissions": entry.get("num_active_submissions"),
                            "grading_progress": entry.get("grading_progress"),
                        }
                        fetch(version, str(assignment) in wanted_evaluations)
                        snapshot["assignments"].append(version)
                finally:
                    browser.close()

            save_dir.mkdir(parents=True, exist_ok=True)
            path = save_dir / "dashboards.json"
            path.write_text(json.dumps(snapshot, indent=2))
            logger.info(f"Saved grading snapshot of course {course} to {path}")
            return path

        return self._with_reauth(lambda: _run_sync_in_thread(_do), headless, username, password)

    def _evaluations_export_in_page(self, page: Page, course: str, assignment: str, save_dir: Path) -> Path:
        """Download one assignment's "Export Evaluations" zip with an authenticated page."""
        url = f"{self._assignment_url(course, assignment)}/export_evaluations"
        response = page.request.get(url, timeout=0)  # built on request; large exams take a while
        if "login" in response.url:
            raise RuntimeError("Authentication session expired. Please re-authenticate.")
        if not response.ok or "zip" not in (response.headers.get("content-type") or ""):
            raise RuntimeError(
                f"Export Evaluations of assignment {assignment} failed: HTTP {response.status} "
                f"({response.headers.get('content-type')})"
            )
        save_dir = Path(save_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        path = save_dir / f"{assignment}_evaluations.zip"
        path.write_bytes(response.body())
        logger.info(f"Saved evaluations of assignment {assignment} to {path}")
        return path

    def save_evaluations_export(
        self,
        course: str,
        assignments: list[str],
        save_dir: Path,
        headless: bool = True,
        username: str | None = None,
        password: str | None = None,
    ) -> list[Path]:
        """Download the "Export Evaluations" zip of each assignment (one CSV per question).

        Returns:
            One ``<assignment id>_evaluations.zip`` path per assignment.
        """

        def _do() -> list[Path]:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    page = browser.new_context(storage_state=self.auth_state_path).new_page()
                    page.goto(f"{self._course_url(course)}/assignments")
                    page.wait_for_load_state("networkidle")
                    if "login" in page.url:
                        raise RuntimeError("Authentication session expired. Please re-authenticate.")
                    return [self._evaluations_export_in_page(page, course, a, save_dir) for a in assignments]
                finally:
                    browser.close()

        return self._with_reauth(lambda: _run_sync_in_thread(_do), headless, username, password)

    @staticmethod
    def export_status(generated_file: dict | None) -> str:
        """Status of a Gradescope generated file ("completed", "failed", or in progress), or "none"."""
        if not generated_file or generated_file.get("id") is None:
            return "none"
        return str(generated_file.get("status") or "pending")

    def _export_submissions_in_page(
        self,
        page: Page,
        course: str,
        assignment: str,
        save_dir: Path,
        fresh: bool,
        extract: bool,
        timeout: float,
    ) -> Path:
        """Export one assignment's submissions with an authenticated page; see save_submissions_export."""
        page.goto(f"{self._assignment_url(course, assignment)}/review_grades")
        page.wait_for_load_state("networkidle")
        if "login" in page.url:
            raise RuntimeError("Authentication session expired. Please re-authenticate.")
        gon = page.evaluate("() => window.gon || {}")
        create_path = gon.get("create_bulk_export_path")
        file_path = gon.get("generated_file_path")
        if not create_path or not file_path:
            raise RuntimeError(f"No Export Submissions on {page.url}")
        generated = gon.get("generated_file") or {}

        if fresh or self.export_status(generated) != "completed":
            csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
            # Resolve against page.url: a POST across the gradescope.com -> www redirect becomes a GET.
            response = page.request.post(
                urljoin(page.url, create_path),
                headers={"X-CSRF-Token": csrf or "", "Accept": "application/json"},
            )
            if not response.ok:
                raise RuntimeError(f"Starting the export failed: HTTP {response.status}: {response.text()[:200]}")
            generated = {"id": response.json()["generated_file_id"], "status": "pending"}
            logger.info(f"Started export {generated['id']} of assignment {assignment}")

        status_url = urljoin(page.url, file_path.replace("generated_file_id", str(generated["id"])) + ".json")
        deadline = time.monotonic() + timeout
        last_progress = None
        while (status := self.export_status(generated)) != "completed":
            if status == "failed":
                raise RuntimeError(f"Gradescope export {generated['id']} of assignment {assignment} failed")
            if time.monotonic() > deadline:
                raise RuntimeError(f"Timed out after {timeout:.0f} s waiting for export {generated['id']}")
            time.sleep(2)
            response = page.request.get(status_url, headers={"Accept": "application/json"})
            if response.ok:
                generated = response.json()
                progress = generated.get("progress")
                if progress != last_progress:
                    logger.info(f"Export {generated.get('id')}: {self.export_status(generated)} {progress}")
                    last_progress = progress

        # The signed S3 URL in the status; the ".zip" endpoint only redirects there. Right after
        # the export completes the object may not be on S3 yet, so retry a 403/404 a few times.
        zip_url = generated.get("url") or urljoin(
            page.url, file_path.replace("generated_file_id", str(generated["id"])) + ".zip"
        )
        save_dir = Path(save_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        zip_path = save_dir / f"assignment_{assignment}_export.zip"
        for attempt in range(6):
            response = page.request.get(zip_url, timeout=0)  # exports can be hundreds of MB
            if response.ok or response.status not in (403, 404) or attempt == 5:
                break
            time.sleep(5)
        if not response.ok:
            raise RuntimeError(f"Downloading export {generated['id']} failed: HTTP {response.status}")
        zip_path.write_bytes(response.body())
        logger.info(f"Saved submissions export of assignment {assignment} to {zip_path}")
        if not extract:
            return zip_path
        return self.extract_submissions_export(zip_path, save_dir)

    @staticmethod
    def extract_submissions_export(zip_path: Path, save_dir: Path) -> Path:
        """Unzip a submissions export into ``save_dir``, replacing an earlier extraction; delete the zip.

        Returns the ``assignment_<id>_export`` folder.
        """
        with zipfile.ZipFile(zip_path) as zf:
            tops = {Path(name).parts[0] for name in zf.namelist() if name.strip("/")}
            if len(tops) != 1:
                raise RuntimeError(f"{zip_path}: expected one top-level folder, found {sorted(tops)}")
            top = save_dir / tops.pop()
            if top.exists():
                shutil.rmtree(top)
            zf.extractall(save_dir)
        zip_path.unlink()
        logger.info(f"Extracted submissions export to {top}")
        return top

    def save_submissions_export(
        self,
        course: str,
        assignments: list[str],
        save_dir: Path,
        fresh: bool = True,
        extract: bool = True,
        timeout: float = 600,
        headless: bool = True,
        username: str | None = None,
        password: str | None = None,
    ) -> list[Path]:
        """Export submissions (the "Export Submissions" button on Review Grades) and download them.

        Gradescope builds the export in the background; this starts one, waits for it, and
        downloads the zip, which holds an ``assignment_<id>_export/`` folder of one PDF per
        submission plus ``submission_metadata.yml``. All assignments share one browser session.

        Args:
            course: Gradescope course ID.
            assignments: Assignment IDs (for a version set, the version assignments; see
                ``export_container_submissions``).
            save_dir: Directory for the downloads.
            fresh: Start a new export even if a completed one exists. The existing one may be
                stale: Gradescope offers it again after more submissions are uploaded.
            extract: Unzip into ``save_dir`` (replacing an earlier extraction) and delete the zip.
            timeout: Seconds to wait for each export to be built.

        Returns:
            One path per assignment: its export folder, or its zip if not ``extract``.
        """

        def _do() -> list[Path]:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    page = browser.new_context(storage_state=self.auth_state_path).new_page()
                    return [
                        self._export_submissions_in_page(page, course, a, save_dir, fresh, extract, timeout)
                        for a in assignments
                    ]
                finally:
                    browser.close()

        return self._with_reauth(lambda: _run_sync_in_thread(_do), headless, username, password)

    def export_container_submissions(
        self,
        course: str,
        container: str,
        save_dir: Path,
        headless: bool = True,
        username: str | None = None,
        password: str | None = None,
        **kwargs,
    ) -> list[Path]:
        """Export the submissions of every version of an assignment container (version set).

        Keyword arguments are passed on to ``save_submissions_export``.
        """

        def _versions() -> list[str]:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    page = browser.new_context(storage_state=self.auth_state_path).new_page()
                    return [aid for aid, _ in self._container_version_links(page, course, container)]
                finally:
                    browser.close()

        versions = self._with_reauth(lambda: _run_sync_in_thread(_versions), headless, username, password)
        return self.save_submissions_export(
            course, versions, save_dir, headless=headless, username=username, password=password, **kwargs
        )

    def send_roster(
        self,
        course: str,
        csv_path: Path,
        notify: bool = False,
        role: str = "Student",
        headless: bool = True,
    ) -> None:
        """Upload users from a csv file to a course on Gradescope.

        Users are added or updated based on the contents of the CSV file.
        For example, the file might include additional staff members to add to the course.
        Or it might contain section information to update existing students.

        Args:
          * course: Gradescope course ID or URL to the course home page
          * csv_path: path to the roster CSV file to upload
          * notify (bool): Whether to notify users by email of being added. Default False.
          * role (str): Role to add users as. Must be one of "Student", "Instructor", "TA", "Reader". Default "Student".
          * headless (bool): Whether to run the browser in headless mode.

        Returns:
            None

        Raises:
            RuntimeError: If roster upload fails or authentication expired.
        """
        if not csv_path.exists():
            raise FileNotFoundError(f"Roster CSV not found: {csv_path}")

        # Validate role parameter
        valid_roles = {"Student", "Instructor", "TA", "Reader"}
        if role not in valid_roles:
            raise ValueError(f"Invalid role '{role}'. Must be one of {valid_roles}")

        # Ensure authentication state exists; trigger a login flow if missing
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(headless=headless)

        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                self._send_roster_session(course, csv_path, notify=notify, role=role, headless=headless)
                return
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(headless=headless)
                    continue
                else:
                    logger.error(f"RuntimeError: {e}")
                    raise

    def _send_roster_session(
        self,
        course: str,
        csv_path: Path,
        notify: bool = False,
        role: str = "Student",
        headless: bool = True,
    ) -> None:
        """Internal method to upload a roster in a single browser session.

        Args:
            course: Gradescope course ID or URL to the course home page
            csv_path: Path to the roster CSV file to upload
            notify (bool): Whether to notify users by email. Default False.
            role (str): Role to add users as. Must be one of "Student", "Instructor", "TA", "Reader". Default "Student".
            headless (bool): Whether to run the browser in headless mode.

        Raises RuntimeError if authentication has expired or upload fails.
        """
        # Map role names to radio button values
        role_to_value = {
            "Student": "0",
            "Instructor": "1",
            "TA": "2",
            "Reader": "3",
        }
        role_value = role_to_value.get(role)
        if role_value is None:
            raise ValueError(f"Invalid role '{role}'. Must be one of {list(role_to_value.keys())}")

        def _do() -> None:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path)
                page = context.new_page()

                # Navigate to the course page
                if course.startswith("http://") or course.startswith("https://"):
                    course_url = course
                else:
                    course_url = f"{self.base_url}/courses/{course}"
                page.goto(course_url)

                # Check if we need to re-login
                if "login" in page.url:
                    browser.close()
                    raise RuntimeError("Authentication session expired. Please re-authenticate.")

                try:
                    # Navigate directly to memberships (roster) page
                    roster_url = course_url.rstrip("/") + "/memberships"
                    page.goto(roster_url)
                    page.wait_for_load_state("networkidle")

                    # Open the Add Students or Staff dialog
                    page.get_by_role(
                        "button", name="Add Students or Staff", exact=False
                    ).click()

                    # Select CSV File option
                    page.get_by_role("button", name="CSV File", exact=False).click()

                    # Trigger file chooser and upload
                    page.get_by_role("button", name="Select CSV", exact=False).click()
                    page.get_by_label("File *Please select a").set_input_files(csv_path)

                    page.get_by_role("button", name="Next", exact=False).click()

                    # The column-matching step. Scope selectors to the visible dialog to
                    # avoid duplicate IDs.
                    dialog = page.locator("dialog").filter(has_text="Import course members")
                    dialog.get_by_text("Match columns from your CSV file").wait_for()

                    # Gradescope expects one "Full Name" column by default and keeps Import
                    # disabled until it is mapped. Our rosters have separate First Name /
                    # Last Name columns, which need the dialog's split-name toggle.
                    full_name_column = dialog.locator("#full_name_column")
                    split_names = dialog.get_by_text(
                        "My CSV file has separate first and last name columns"
                    )
                    if (
                        full_name_column.count() > 0
                        and not full_name_column.input_value()
                        and split_names.is_visible()
                    ):
                        split_names.click()
                        logger.debug("Mapped separate first and last name columns")

                    # Set notify and role with JavaScript (the inputs may be styled
                    # invisible). The notify box starts checked, so it must be found and
                    # verified: otherwise every imported user would be emailed.
                    notify_checkbox = dialog.locator("#notify_by_email")
                    if notify_checkbox.count() == 0:
                        raise RuntimeError("Email-notification checkbox not found in import dialog")
                    if notify_checkbox.is_checked() != notify:
                        notify_checkbox.evaluate("el => el.click()")
                    if notify_checkbox.is_checked() != notify:
                        raise RuntimeError(f"Could not set email notification to {notify}")
                    logger.debug(f"Notify checkbox set to: {notify}")

                    role_radio = dialog.locator(f"input[name='options[role]'][value='{role_value}']")
                    if role_radio.count() == 0:
                        raise RuntimeError(f"Role option {role!r} not found in import dialog")
                    role_radio.evaluate("el => el.click()")
                    if not role_radio.is_checked():
                        raise RuntimeError(f"Could not select role {role!r}")
                    logger.debug(f"Role set to: {role}")

                    import_button = dialog.get_by_role("button", name="Import", exact=False)
                    try:
                        expect(import_button).to_be_enabled(timeout=10000)
                    except AssertionError:
                        raise RuntimeError(
                            "Import button is disabled: Gradescope could not map the CSV's "
                            "name/email columns"
                        ) from None
                    import_button.click()

                    # Wait for the import to finish: the page is already idle when Import is
                    # clicked, so waiting on load state alone closes the browser too early and
                    # the import is silently dropped. Gradescope posts a flash message when done.
                    flash_messages = page.locator(".alert.alert-flashMessage")
                    try:
                        flash_messages.first.wait_for(state="visible", timeout=60000)
                    except PlaywrightTimeoutError:
                        logger.warning("No confirmation from Gradescope after roster import.")

                    # Extract and log all flash messages
                    if flash_messages.count() > 0:
                        for i in range(flash_messages.count()):
                            flash = flash_messages.nth(i)
                            message_text = flash.locator("span").first.text_content()
                            if message_text:
                                message_text = message_text.strip()
                                # Determine message type based on alert class
                                alert_class = flash.get_attribute("class") or ""
                                if "alert-success" in alert_class:
                                    logger.success(message_text)
                                elif "alert-warning" in alert_class:
                                    logger.warning(message_text)
                                elif "alert-error" in alert_class:
                                    logger.error(message_text)
                                else:
                                    logger.info(message_text)
                    else:
                        logger.info("Roster upload submitted.")

                    browser.close()
                except Exception as e:
                    browser.close()
                    raise RuntimeError(f"Error during roster upload: {e}") from e

        _run_sync_in_thread(_do)

    def list_assignments(self, course: str, headless: bool = True) -> list[dict]:
        """Fetch the assignment/quiz-container list from a course's Assignments page.

        Args:
            course: Gradescope course ID or URL to the course home page.
            headless: Whether to run the browser in headless mode.

        Returns:
            list[dict]: Raw ``table_data`` entries from the Assignments page, mixing
                ``type: "assignment"`` and ``type: "assignment_container"`` records.
                Each entry has a ``url`` field (relative path) usable for further requests.

        Raises:
            RuntimeError: If authentication has expired.
        """
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(headless=headless)

        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                return self._list_assignments_session(course, headless)
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(headless=headless)
                    continue
                logger.error(f"RuntimeError: {e}")
                raise
        return []

    def _list_assignments_session(self, course: str, headless: bool) -> list[dict]:
        """Internal: fetch the Assignments page's embedded table data in one browser session.

        Raises RuntimeError if authentication has expired.
        """
        def _do() -> list[dict]:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path)
                page = context.new_page()

                if course.startswith("http://") or course.startswith("https://"):
                    course_url = course.rstrip("/")
                else:
                    course_url = f"{self.base_url}/courses/{course}"
                page.goto(f"{course_url}/assignments")
                page.wait_for_load_state("networkidle")

                if "login" in page.url:
                    browser.close()
                    raise RuntimeError("Authentication session expired. Please re-authenticate.")

                # The Assignments page renders its full table as one embedded JSON blob.
                table_data = self._read_assignments_table(page)

                browser.close()
                return table_data

        return _run_sync_in_thread(_do)

    def post_all_grades(self, course: str, headless: bool = True) -> list[dict]:
        """Post grades to the linked LMS for every eligible assignment in a course.

        For each standalone assignment or quiz/exam version-container (individual quiz
        versions are skipped; their container posts grades for all versions at once),
        visits its Review Grades page and, if grades are published there and an LMS
        resource link is present, POSTs to the same endpoint the "Post Grades" button
        uses.

        Args:
            course: Gradescope course ID or URL to the course home page.
            headless: Whether to run the browser in headless mode.

        Returns:
            list[dict]: One result dict per assignment/container attempted, each with
                ``id``, ``title``, ``type``, ``url`` and ``status`` (one of
                ``"posted"``, ``"skipped-unpublished"``, ``"skipped-not-linked"``,
                ``"skipped-no-grades"``, ``"error"``), plus ``detail`` on error.

        Raises:
            RuntimeError: If authentication has expired.
        """
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(headless=headless)

        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                return self._post_all_grades_session(course, headless)
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(headless=headless)
                    continue
                logger.error(f"RuntimeError: {e}")
                raise
        return []

    @staticmethod
    def _is_assignment_published(entry: dict, page: Page) -> bool:
        is_published = entry.get("is_published")
        if is_published is not None:
            return bool(is_published)

        return any(
            page.get_by_role("button", name=label).count() > 0
            for label in ("Unpublish Grades", "Unpublish All Grades")
        )

    def _post_all_grades_session(self, course: str, headless: bool) -> list[dict]:
        """Internal: enumerate and post grades for one course in a single browser session.

        Raises RuntimeError if authentication has expired or the Assignments page
        can't be loaded; per-assignment failures are captured in the returned results
        instead of raising, so one bad assignment doesn't abort the whole course.
        """
        def _do() -> list[dict]:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(storage_state=self.auth_state_path)
                page = context.new_page()

                if course.startswith("http://") or course.startswith("https://"):
                    course_url = course.rstrip("/")
                else:
                    course_url = f"{self.base_url}/courses/{course}"
                page.goto(f"{course_url}/assignments")
                page.wait_for_load_state("networkidle")

                if "login" in page.url:
                    browser.close()
                    raise RuntimeError("Authentication session expired. Please re-authenticate.")

                table = page.locator('[data-react-class="AssignmentsTable"]')
                table_data = []
                if table.count() > 0:
                    props = json.loads(table.get_attribute("data-react-props") or "{}")
                    table_data = props.get("table_data", [])

                results: list[dict] = []
                for entry in table_data:
                    entry_type = entry.get("type")
                    entry_url = entry.get("url")
                    if entry_type != "assignment_container" and entry_type != "assignment":
                        continue
                    if entry_type == "assignment" and entry.get("container_id"):
                        # An individual quiz/exam version; its container posts for all versions.
                        continue
                    if not entry_url:
                        continue

                    result = {
                        "id": entry.get("id"),
                        "title": entry.get("title"),
                        "type": entry_type,
                        "url": entry_url,
                    }

                    try:
                        review_url = f"{self.base_url}{entry_url}/review_grades"
                        page.goto(review_url)
                        page.wait_for_load_state("networkidle")

                        if "login" in page.url:
                            browser.close()
                            raise RuntimeError(
                                "Authentication session expired. Please re-authenticate."
                            )

                        if not self._is_assignment_published(entry, page):
                            result["status"] = "skipped-unpublished"
                            results.append(result)
                            continue

                        post_grades_el = page.locator('[data-react-class="PostGrades"]')
                        if post_grades_el.count() == 0:
                            result["status"] = "skipped-not-linked"
                            results.append(result)
                            continue

                        post_props = json.loads(
                            post_grades_el.get_attribute("data-react-props") or "{}"
                        )
                        post_grades_path = post_props.get("postGradesPath")
                        if not post_props.get("gradesPresent") or not post_grades_path:
                            result["status"] = "skipped-no-grades"
                            results.append(result)
                            continue

                        csrf_token = page.locator('meta[name="csrf-token"]').get_attribute(
                            "content"
                        )
                        # Resolve against page.url (not self.base_url): gradescope.com redirects
                        # to www.gradescope.com, and a POST across that redirect gets downgraded
                        # to a GET, 404-ing on this POST-only route.
                        post_url = urljoin(page.url, post_grades_path)
                        response = page.request.post(
                            post_url,
                            headers={
                                "X-CSRF-Token": csrf_token or "",
                                "Accept": "application/json",
                            },
                        )
                        if response.ok:
                            result["status"] = "posted"
                            result["lms_name"] = post_props.get("lmsName")
                            logger.success(
                                f"Posted grades for '{entry.get('title')}' to "
                                f"{post_props.get('lmsName')}"
                            )
                        else:
                            result["status"] = "error"
                            result["detail"] = f"HTTP {response.status}: {response.text()}"
                            logger.error(
                                f"Failed to post grades for '{entry.get('title')}': "
                                f"{result['detail']}"
                            )
                    except RuntimeError:
                        raise
                    except Exception as exc:
                        result["status"] = "error"
                        result["detail"] = str(exc)
                        logger.error(f"Error posting grades for '{entry.get('title')}': {exc}")

                    results.append(result)

                browser.close()
                return results

        return _run_sync_in_thread(_do)

    def _course_url(self, course: str) -> str:
        """URL of a course home page, given a course ID or course URL."""
        if course.startswith("http://") or course.startswith("https://"):
            return course.rstrip("/")
        return f"{self.base_url}/courses/{course}"

    def _assignment_url(self, course: str, assignment: str) -> str:
        """URL of an assignment, given a course ID or course URL."""
        return f"{self._course_url(course)}/assignments/{assignment}"

    @staticmethod
    def _read_assignments_table(page: Page) -> list[dict]:
        """The Assignments page's embedded table data (the page must be loaded)."""
        table = page.locator('[data-react-class="AssignmentsTable"]')
        if table.count() == 0:
            return []
        return json.loads(table.get_attribute("data-react-props") or "{}").get("table_data", [])

    def replace_template_pdf(
        self,
        course: str,
        assignment: str,
        pdf_path: Path,
        allow_region_shift: bool = False,
        dry_run: bool = False,
        headless: bool = True,
    ) -> dict:
        """Replace an assignment's template PDF and re-save its outline.

        This is the settings page's "Replace PDF" followed by "Save Assignment"
        and, on the outline page that follows, "Save Outline".

        A templated assignment (Exam/Quiz) has question regions drawn on its
        template, which a new PDF can leave misplaced; it is refused unless
        ``allow_region_shift`` is set. A variable-length assignment (Problem
        Set) has no regions.

        Args:
            course: Gradescope course ID or URL to the course home page.
            assignment: Gradescope assignment ID, or the assignment's title
                (matched ignoring case; it must be unique in the course).
            pdf_path: The new template PDF.
            allow_region_shift: Proceed even if the assignment has question regions.
            dry_run: Find the form controls and report, but submit nothing.
            headless: Whether to run the browser in headless mode.

        Returns:
            dict: ``course``, ``assignment``, ``title``, ``pdf``, ``type``,
                ``regions_need_review``, ``uploaded``, ``outline_saved``,
                ``outline_url`` and ``dry_run``.

        Raises:
            RuntimeError: If authentication has expired or a save fails.
            LookupError: If no assignment, or more than one, has the given title.
            PermissionError: If the assignment has question regions and
                ``allow_region_shift`` is not set.
        """
        pdf_path = validate_pdf(pdf_path)
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(headless=headless)

        # Stages completed so far, so a retry never uploads twice.
        state: dict = {}
        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                return self._replace_template_pdf_session(
                    course, assignment, pdf_path, allow_region_shift, dry_run, headless, state
                )
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(headless=headless)
                    continue
                raise
        raise AssertionError("unreachable")

    def _replace_template_pdf_session(
        self,
        course: str,
        assignment: str,
        pdf_path: Path,
        allow_region_shift: bool,
        dry_run: bool,
        headless: bool,
        state: dict,
    ) -> dict:
        """Internal: replace a template PDF in a single browser session.

        ``state`` carries the result and completed stages across a
        re-authentication retry. Raises RuntimeError if authentication has expired.
        """

        def _expired(page: Page) -> None:
            if "login" in page.url:
                raise RuntimeError("Authentication session expired. Please re-authenticate.")

        def _do() -> dict:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    context = browser.new_context(storage_state=self.auth_state_path)
                    if dry_run:
                        # A dry run must not change anything.
                        context.route(
                            "**/*",
                            lambda route: route.continue_()
                            if route.request.method in ("GET", "HEAD")
                            else route.abort(),
                        )
                    page = context.new_page()

                    if "assignment_id" not in state:
                        if assignment.isdigit():
                            state["assignment_id"] = assignment
                        else:
                            # Look the title up on the Assignments page.
                            page.goto(f"{self._course_url(course)}/assignments")
                            page.wait_for_load_state("networkidle")
                            _expired(page)
                            state["assignment_id"] = find_assignment_id(
                                self._read_assignments_table(page), assignment
                            )
                    assignment_id = state["assignment_id"]
                    assignment_url = self._assignment_url(course, assignment_id)
                    outline_url = f"{assignment_url}/outline/edit"

                    if not state.get("uploaded"):
                        page.goto(f"{assignment_url}/edit")
                        page.wait_for_load_state("domcontentloaded")
                        _expired(page)
                        form = page.locator("form#assignment_form")
                        try:
                            form.wait_for(state="attached", timeout=30000)
                        except PlaywrightTimeoutError as exc:
                            raise RuntimeError(f"No assignment settings form at {assignment_url}/edit") from exc

                        checked = form.locator("input[name='assignment[submission_type]']:checked")
                        submission_type = checked.get_attribute("value") if checked.count() else None
                        needs_review = template_has_regions(submission_type)
                        # The title is an input, or fixed text when the assignment is linked to an LMS.
                        title_input = form.locator("#assignment_title")
                        locked_title = page.locator(".lockedAssignmentName--title")
                        if title_input.count():
                            title = title_input.input_value()
                        elif locked_title.count():
                            title = locked_title.first.inner_text().strip()
                        else:
                            title = f"assignment {assignment_id}"
                        state["result"] = {
                            "course": course,
                            "assignment": assignment_id,
                            "title": title,
                            "pdf": str(pdf_path),
                            "type": SUBMISSION_TYPE_LABELS.get(submission_type, "unknown"),
                            "regions_need_review": needs_review,
                            "uploaded": False,
                            "outline_saved": False,
                            "outline_url": outline_url,
                            "dry_run": dry_run,
                        }
                        result = state["result"]
                        if needs_review and not allow_region_shift and not dry_run:
                            raise PermissionError(
                                f"'{result['title']}' is of type {result['type']}: {REGION_WARNING}. "
                                "Pass allow_region_shift (--exam-ok) to replace its PDF anyway."
                            )

                        # "Replace PDF" is a styled label for this hidden file input.
                        # The Save button sits in the action bar, outside the <form> element.
                        file_input = page.locator("input[type='file'][name='template_pdf']")
                        save = page.get_by_role("button", name="Save Assignment")
                        if file_input.count() == 0 or save.count() == 0:
                            raise RuntimeError("Could not find the Replace PDF input or Save Assignment button")
                        file_input.set_input_files(pdf_path)
                        if dry_run:
                            logger.info(f"Dry run: ready to replace the PDF of '{result['title']}'; nothing submitted")
                            return result

                        save.click()
                        try:
                            page.wait_for_url("**/outline/edit", timeout=120000)
                        except PlaywrightTimeoutError as exc:
                            _expired(page)
                            raise RuntimeError(
                                f"Save Assignment did not lead to the outline page (now at {page.url})"
                            ) from exc
                        state["uploaded"] = result["uploaded"] = True
                        logger.info(f"Replaced the template PDF of '{result['title']}'")
                    else:
                        page.goto(outline_url)
                        _expired(page)

                    result = state["result"]
                    save_outline = page.get_by_role("button", name="Save Outline")
                    save_outline.wait_for(state="visible", timeout=60000)
                    with page.expect_response(
                        lambda r: r.request.method != "GET" and f"/assignments/{assignment_id}" in r.url,
                        timeout=120000,
                    ) as response_info:
                        save_outline.click()
                    response = response_info.value
                    if not response.ok and response.status not in (301, 302, 303):
                        raise RuntimeError(f"Save Outline failed: HTTP {response.status}")
                    state["outline_saved"] = result["outline_saved"] = True
                    logger.info(f"Saved the outline of '{result['title']}'")
                    return result
                finally:
                    browser.close()

        return _run_sync_in_thread(_do)

    def setup_exam(
        self,
        config: ExamConfig,
        replace_rubrics: bool = False,
        dry_run: bool = False,
        headless: bool = True,
        group_versions: bool = True,
    ) -> dict:
        """Create a multi-version exam: assignments, outlines, rubrics and version set.

        For each version, in order: create its Exam/Quiz assignment from its
        PDF (if no assignment has its title), save its outline (if it has
        none), import its rubric (questions whose rubric already matches
        are left alone), and set its student visibility (if the config gives
        one). Then group the versions into a version set titled
        ``config.title`` (if they are not grouped already). A step whose file
        the config does not name is skipped, so a run that stops partway can
        be repeated.

        Args:
            config: The exam, from ``load_exam_config``.
            replace_rubrics: Replace a question's rubric that differs from the file.
            dry_run: Report what would change, but send nothing.
            headless: Whether to run the browser in headless mode.
            group_versions: Group the versions into a version set. False leaves
                them as they are, for setting up some of an exam's versions
                now and grouping them all on a later run.

        Returns:
            dict: ``versions``, a list with each version's ``version``,
                ``title``, ``assignment`` (None if not created yet), ``log``
                (a line per step) and ``rubric`` (the result of
                ``import_assignment_rubric``, if run); and ``version_set``,
                a line about the grouping.

        Raises:
            RuntimeError: If authentication has expired or a request fails.
            LookupError: If a title matches more than one assignment, or an
                assignment is missing and the config names no PDF for it.
            ValueError: If an outline or rubric does not fit its assignment.
        """
        course = config.course

        def _assignments(page: Page) -> list[dict]:
            page.goto(f"{self._course_url(course)}/assignments")
            page.wait_for_load_state("networkidle")
            if "login" in page.url:
                raise RuntimeError("Authentication session expired. Please re-authenticate.")
            return self._read_assignments_table(page)

        def _do() -> dict:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    context = browser.new_context(storage_state=self.auth_state_path)
                    if dry_run:
                        # A dry run must not change anything.
                        context.route(
                            "**/*",
                            lambda route: route.continue_()
                            if route.request.method in ("GET", "HEAD")
                            else route.abort(),
                        )
                    page = context.new_page()
                    table_data = _assignments(page)

                    # Look every assignment up before changing anything.
                    results = []
                    for v in config.versions:
                        ids = (
                            [v.assignment] if v.assignment.isdigit() else assignments_titled(table_data, v.assignment)
                        )
                        if len(ids) > 1:
                            raise LookupError(
                                f"More than one assignment is titled '{v.assignment}' (IDs {', '.join(ids)})"
                            )
                        if not ids and v.pdf is None:
                            raise LookupError(f"No assignment titled '{v.assignment}', and no pdf to create it from")
                        results.append({
                            "version": v.name,
                            "title": v.assignment,
                            "assignment": ids[0] if ids else None,
                            "log": [],
                            "rubric": None,
                        })

                    visibility = config.student_visibility
                    for v, result in zip(config.versions, results, strict=True):
                        log = result["log"]
                        if result["assignment"] is None:
                            if dry_run:
                                log.append(f"would create it from {v.pdf.name}, then add its outline and rubric")
                                if visibility:
                                    log.append(f"would set student visibility to {visibility}")
                                continue
                            result["assignment"] = create_exam_assignment(
                                page, self.base_url, course, v.assignment, v.pdf
                            )
                            log.append(f"created it from {v.pdf.name}")
                        assignment = result["assignment"]

                        if v.outline is not None:
                            outline = json.loads(v.outline.read_text())
                            if dry_run:
                                saved = read_outline_page(page, self.base_url, course, assignment).get("outline")
                                if saved:
                                    log.append("outline already saved")
                                else:
                                    log.append(f"would save the outline from {v.outline.name}")
                                if not saved:
                                    if v.rubric is not None:
                                        log.append("would import the rubric after the outline")
                                    if visibility:
                                        log.append(f"would set student visibility to {visibility}")
                                    continue
                            elif save_outline(page, self.base_url, course, assignment, outline):
                                log.append(f"saved the outline from {v.outline.name}")
                            else:
                                log.append("outline already saved; left alone")

                        if v.rubric is not None:
                            data = json.loads(v.rubric.read_text())
                            result["rubric"] = import_assignment_rubric(
                                page, self.base_url, course, assignment, data, replace_rubrics, dry_run
                            )

                        if visibility:
                            if dry_run:
                                current = read_student_visibility(page, self.base_url, course, assignment)
                                changed = current != visibility
                            else:
                                changed = set_student_visibility(page, self.base_url, course, assignment, visibility)
                            if not changed:
                                log.append(f"student visibility already {visibility}")
                            else:
                                log.append(("would set" if dry_run else "set") + f" student visibility to {visibility}")

                    if not group_versions:
                        return {"versions": results, "version_set": "left the versions' grouping alone"}
                    ids = [r["assignment"] for r in results]
                    if None not in ids:
                        table_data = _assignments(page)
                    containers = {container_of(table_data, a) if a else None for a in ids}
                    if containers == {None}:
                        if dry_run:
                            version_set = f"would group the versions into a version set titled '{config.title}'"
                        else:
                            create_version_set(page, course, config.title, ids)
                            version_set = f"grouped the versions into a version set titled '{config.title}'"
                    elif len(containers) == 1:
                        version_set = f"already grouped in version set {containers.pop()}"
                    else:
                        raise RuntimeError(
                            "Some versions are already in a version set and some are not, or in different ones; "
                            "group them by hand on the Assignments page"
                        )
                    return {"versions": results, "version_set": version_set}
                finally:
                    browser.close()

        return self._with_reauth(lambda: _run_sync_in_thread(_do), headless)

    def _delete_rows(
        self,
        course: str,
        kind: str,
        wanted: list[str],
        delete: Callable[[Page, str, str], None],
        force: bool,
        dry_run: bool,
        confirm: Callable[[dict], bool] | None,
        headless: bool,
    ) -> dict:
        """Find rows of the Assignments page (see ``find_rows``) and delete them.

        Anything with submissions is refused unless ``force`` is set, before
        anything is deleted. ``confirm`` is called with the plan first.
        """

        def _do() -> dict:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    context = browser.new_context(storage_state=self.auth_state_path)
                    if dry_run:
                        # A dry run must not change anything.
                        context.route(
                            "**/*",
                            lambda route: route.continue_()
                            if route.request.method in ("GET", "HEAD")
                            else route.abort(),
                        )
                    page = context.new_page()
                    page.goto(f"{self._course_url(course)}/assignments")
                    page.wait_for_load_state("networkidle")
                    if "login" in page.url:
                        raise RuntimeError("Authentication session expired. Please re-authenticate.")
                    found, missing = find_rows(self._read_assignments_table(page), kind, wanted)
                    plan = {"found": found, "missing": missing}

                    if not found:
                        return plan | {"status": "nothing to delete"}
                    with_work = [f"{r['title']} ({r['id']})" for r in found if r["submissions"]]
                    if with_work and not force:
                        raise RuntimeError(
                            f"{', '.join(with_work)} {'has' if len(with_work) == 1 else 'have'} submissions. "
                            "Use force to delete anyway."
                        )
                    if dry_run:
                        return plan | {"status": "dry run"}
                    if confirm is not None and not confirm(plan):
                        return plan | {"status": "cancelled"}
                    for r in found:
                        delete(page, course, r["id"])
                        logger.info(f"deleted {kind.replace('_', ' ')} {r['id']} ({r['title']})")
                    return plan | {"status": "deleted"}
                finally:
                    browser.close()

        return self._with_reauth(lambda: _run_sync_in_thread(_do), headless)

    def delete_assignments(
        self,
        course: str,
        assignments: list[str],
        force: bool = False,
        dry_run: bool = False,
        confirm: Callable[[dict], bool] | None = None,
        headless: bool = True,
    ) -> dict:
        """Delete assignments of any kind, with their templates, outlines and submissions.

        Args:
            course: Gradescope course ID.
            assignments: Assignment IDs or titles (matched ignoring case;
                each title must be unique in the course).
            force: Delete even if some assignment has submissions.
            dry_run: Report what would be deleted, but send nothing.
            confirm: Called with the plan before anything is deleted;
                deletion goes ahead only if it returns True.
            headless: Whether to run the browser in headless mode.

        Returns:
            dict: ``found`` (``{"id", "title", "submissions"}`` for each),
                ``missing`` (the IDs or titles not found) and ``status``:
                "nothing to delete", "dry run", "cancelled" or "deleted".

        Raises:
            RuntimeError: If authentication has expired, a request fails, or
                an assignment has submissions and ``force`` is not set.
            LookupError: If a title matches more than one assignment.
        """
        return self._delete_rows(course, "assignment", assignments, delete_assignment,
                                 force, dry_run, confirm, headless)

    def delete_assignment_containers(
        self,
        course: str,
        containers: list[str],
        force: bool = False,
        dry_run: bool = False,
        confirm: Callable[[dict], bool] | None = None,
        headless: bool = True,
    ) -> dict:
        """Delete assignment containers (version sets). Their assignments are kept, ungrouped.

        Arguments, return value and exceptions are as for ``delete_assignments``,
        with containers in place of assignments. A container with submissions
        is refused unless ``force`` is set, although deleting it keeps them.
        """
        return self._delete_rows(course, "assignment_container", containers, delete_assignment_container,
                                 force, dry_run, confirm, headless)

    def export_outline(self, course: str, assignment: str, headless: bool = True) -> dict:
        """An assignment's saved outline, as an outline file for ``setup_exam``.

        Args:
            course: Gradescope course ID.
            assignment: Gradescope assignment ID, or the assignment's title
                (matched ignoring case; it must be unique in the course).
            headless: Whether to run the browser in headless mode.

        Returns:
            dict: ``identification_regions`` and ``question_data``; see
                ``edubag.gradescope.setup``.

        Raises:
            RuntimeError: If authentication has expired or the assignment has no outline.
            LookupError: If no assignment, or more than one, has the given title.
        """

        def _do() -> dict:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    context = browser.new_context(storage_state=self.auth_state_path)
                    page = context.new_page()
                    assignment_id = assignment
                    if not assignment.isdigit():
                        page.goto(f"{self._course_url(course)}/assignments")
                        page.wait_for_load_state("networkidle")
                        if "login" in page.url:
                            raise RuntimeError("Authentication session expired. Please re-authenticate.")
                        assignment_id = find_assignment_id(self._read_assignments_table(page), assignment)
                    props = read_outline_page(page, self.base_url, course, assignment_id)
                    if not props.get("outline"):
                        raise RuntimeError(f"Assignment {assignment_id} has no saved outline")
                    return outline_from_page(props)
                finally:
                    browser.close()

        return self._with_reauth(lambda: _run_sync_in_thread(_do), headless)

    def _scans_url(self, course: str, assignment: str, container: bool) -> str:
        """URL of the Manage Scans page of an assignment, or of a version set's container."""
        kind = "assignment_containers" if container else "assignments"
        return f"{self._course_url(course)}/{kind}/{assignment}/submission_batches"

    @staticmethod
    def scan_batch_summary(batch: dict) -> dict:
        """The useful fields of a Manage Scans batch, as listed in its JSON."""
        attachment = batch.get("pdf_attachment") or {}
        return {
            "batch": batch.get("id"),
            "file": attachment.get("filename"),
            "pages": batch.get("page_count"),
            "complete_status": batch.get("complete_status"),
            "status": batch.get("status"),
            "upload_status": attachment.get("status_string"),
            "submissions": batch.get("num_active_submissions"),
        }

    def upload_scans(
        self,
        course: str,
        assignment: str,
        pdf_paths: list[Path],
        container: bool = False,
        allow_duplicates: bool = False,
        wait: bool = True,
        timeout: float = 900,
        dry_run: bool = False,
        headless: bool = True,
    ) -> list[dict]:
        """Upload scanned PDFs on an assignment's Manage Scans page.

        Gradescope splits each uploaded PDF into submissions (for a bubble sheet
        assignment, by the markers on the sheet) and matches them to students by
        their name and ID regions. A PDF whose split it can't propose needs
        "Show" and "Create Submissions" by hand.

        Args:
            course: Gradescope course ID or URL to the course home page.
            assignment: Gradescope assignment ID, or a container ID with ``container``.
            pdf_paths: The PDFs to upload, each becoming one batch.
            container: ``assignment`` is an assignment container (version set).
            allow_duplicates: Upload a PDF even if a batch with its file name exists.
            wait: Wait for Gradescope to finish processing each batch, not just
                to receive it.
            timeout: Seconds to wait for the uploads (and processing, with ``wait``).
            dry_run: Check the page and the duplicates, but upload nothing.
            headless: Whether to run the browser in headless mode.

        Returns:
            list[dict]: One summary per PDF (see ``scan_batch_summary``), with ``path``;
                with ``dry_run``, only ``path`` and ``file``.

        Raises:
            RuntimeError: If authentication has expired, or an upload fails or times out.
            FileExistsError: If a PDF's name matches an existing batch and
                ``allow_duplicates`` is not set.
        """
        pdf_paths = [validate_pdf(p) for p in pdf_paths]
        names = [p.name for p in pdf_paths]
        if len(set(names)) != len(names):
            raise ValueError(f"Several PDFs share a file name: {names}")
        if not self.auth_state_path.exists():
            logger.warning(
                f"Auth state file not found at {self.auth_state_path}. Running authentication..."
            )
            self.authenticate(headless=headless)

        # Batches that existed before this call, so a retry never uploads twice.
        state: dict = {}
        max_retries = 1
        for attempt in range(max_retries + 1):
            try:
                return self._upload_scans_session(
                    course, assignment, pdf_paths, container, allow_duplicates, wait, timeout,
                    dry_run, headless, state,
                )  # fmt: skip
            except RuntimeError as e:
                if attempt < max_retries and _is_auth_expired(e):
                    logger.warning(f"RuntimeError: {e} Re-authenticating...")
                    if self.auth_state_path.exists():
                        self.auth_state_path.unlink()
                    self.authenticate(headless=headless)
                    continue
                raise
        raise AssertionError("unreachable")

    def _upload_scans_session(
        self,
        course: str,
        assignment: str,
        pdf_paths: list[Path],
        container: bool,
        allow_duplicates: bool,
        wait: bool,
        timeout: float,
        dry_run: bool,
        headless: bool,
        state: dict,
    ) -> list[dict]:
        """Internal: upload scans in a single browser session.

        ``state["before"]`` holds the IDs of batches that existed before the first
        attempt. Raises RuntimeError if authentication has expired.
        """
        url = self._scans_url(course, assignment, container)
        names = [path.name for path in pdf_paths]

        def _do() -> list[dict]:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                try:
                    context = browser.new_context(storage_state=self.auth_state_path)
                    if dry_run:
                        # A dry run must not change anything.
                        context.route(
                            "**/*",
                            lambda route: route.continue_()
                            if route.request.method in ("GET", "HEAD")
                            else route.abort(),
                        )
                    page = context.new_page()
                    page.goto(url)
                    page.wait_for_load_state("networkidle")
                    if "login" in page.url:
                        raise RuntimeError("Authentication session expired. Please re-authenticate.")

                    def batches() -> list[dict]:
                        response = page.request.get(f"{url}.json")
                        if not response.ok:
                            raise RuntimeError(f"Could not read the batches at {url}: HTTP {response.status}")
                        return response.json().get("batches") or []

                    current = batches()
                    state.setdefault("before", {b["id"] for b in current})
                    new = {
                        (b.get("pdf_attachment") or {}).get("filename")
                        for b in current
                        if b["id"] not in state["before"]
                    }
                    # Files that a re-authenticated retry has already uploaded.
                    todo = [path for path in pdf_paths if path.name not in new]
                    if not allow_duplicates:
                        existing = {
                            (b.get("pdf_attachment") or {}).get("filename")
                            for b in current
                            if b["id"] in state["before"]
                        }
                        dups = [path.name for path in todo if path.name in existing]
                        if dups:
                            raise FileExistsError(
                                f"Already uploaded to {url}: {', '.join(dups)}. "
                                "Pass allow_duplicates (--allow-duplicates) to upload again."
                            )

                    # "Select PDF Files" opens this Dropzone input.
                    file_input = page.locator("input.dz-hidden-input[type='file']")
                    if file_input.count() == 0:
                        raise RuntimeError(f"No scan upload input on {url}")
                    if dry_run:
                        logger.info(f"Dry run: ready to upload {len(todo)} PDF(s) to {url}; nothing uploaded")
                        return [{"path": str(path), "file": path.name} for path in pdf_paths]

                    if todo:
                        file_input.set_input_files(todo)
                        logger.info(f"Uploading {', '.join(path.name for path in todo)} to {url}")

                    def ours() -> dict[str, dict]:
                        found = {}
                        for b in batches():
                            name = (b.get("pdf_attachment") or {}).get("filename")
                            if b["id"] not in state["before"] and name in names:
                                found[name] = b
                        return found

                    deadline = time.monotonic() + timeout
                    while True:
                        errors = [
                            t.strip()
                            for t in page.locator(".dz-error-message").all_inner_texts()
                            if t.strip()
                        ]
                        if errors:
                            raise RuntimeError(f"Upload failed: {'; '.join(errors)}")
                        found = ours()
                        received = len(found) == len(names)
                        processed = all(
                            b.get("complete_status") == "ready"
                            or (b.get("pdf_attachment") or {}).get("status_string") == "failed"
                            for b in found.values()
                        )
                        if received and (processed or not wait):
                            break
                        if time.monotonic() > deadline:
                            missing = [n for n in names if n not in found]
                            pending = [n for n, b in found.items() if b.get("complete_status") != "ready"]
                            raise RuntimeError(
                                f"Timed out after {timeout:.0f}s; not received: {missing or 'none'}; "
                                f"still processing: {pending or 'none'}"
                            )
                        page.wait_for_timeout(3000)

                    results = []
                    for path in pdf_paths:
                        summary = {"path": str(path), **self.scan_batch_summary(found[path.name])}
                        logger.info(
                            f"{path.name}: batch {summary['batch']}, {summary['pages']} pages, "
                            f"{summary['status']}, {summary['submissions']} submissions"
                        )
                        results.append(summary)
                    return results
                finally:
                    browser.close()

        return _run_sync_in_thread(_do)
