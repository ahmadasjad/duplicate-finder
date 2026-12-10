"""UI components and logic."""

import hashlib
import logging
import math
import pandas as pd

from typing import Any, Optional

import streamlit as st

from app.utils import human_readable_size
from app.storage_providers import get_storage_providers, get_provider_info
from app.storage_providers.base import ScanFilterOptions
from app.storage_providers.exceptions import NoDuplicateException, NoFileFoundException

# Optional mount manager for Google Drive (import lazily and handle failure gracefully)
gdrive_mount_manager: Optional[Any] = None
try:
    from app.storage_providers.google_drive import mount_manager as _gdrive_mount_manager
    gdrive_mount_manager = _gdrive_mount_manager
except Exception:
    gdrive_mount_manager = None

logger = logging.getLogger(__name__)


class DuplicateFinderUI:
    """UI class for rendering and managing the Duplicate File Finder app."""

    def __init__(self):
        self.setup_page_config()
        self.init_session_state()

    def setup_page_config(self):
        """Configure the Streamlit page settings."""
        st.set_page_config(
            page_title="Duplicate File Finder",
            page_icon="📂",
            layout="wide",
            initial_sidebar_state="expanded"
        )

    def init_session_state(self):
        """Initialize session state variables."""
        if 'duplicates' not in st.session_state:
            st.session_state.duplicates = None
        if 'selected_provider' not in st.session_state:
            st.session_state.selected_provider = None
        if 'previous_provider' not in st.session_state:
            st.session_state.previous_provider = None
        if 'per_page' not in st.session_state:
            st.session_state.per_page = 5
        if 'page' not in st.session_state:
            st.session_state.page = 0

    def render_sidebar(self, providers, provider_info):
        """Render the sidebar with provider selection and display settings."""
        with st.sidebar:
            st.header("Storage Provider")

            if not providers:
                st.error("No storage providers are currently enabled. Please check the configuration.")
                return None

            provider_names = list(providers.keys())
            selected_provider_name = st.selectbox(
                "Choose where to scan for duplicates:",
                provider_names,
                index=0,
                key="provider_selector"
            )

            # Reset duplicates if provider changes
            if (st.session_state.previous_provider is not None and
                st.session_state.previous_provider != selected_provider_name):
                st.session_state.duplicates = None
                st.session_state.page = 0
                if 'is_authenticated' in st.session_state:
                    del st.session_state.is_authenticated  # Clear authentication status

            st.session_state.previous_provider = selected_provider_name

            self.render_display_settings()

            # Show authentication status
            selected_provider = providers[selected_provider_name]
            info = provider_info.get(selected_provider_name, {})
            is_auth = False
            if info.get("requires_auth", False):
                is_auth = selected_provider.authenticate()
                if not is_auth:
                    st.caption("⚠️ Authentication required")

            # Google Drive mount/unmount controls (only available when authenticated)
            if selected_provider_name == "Google Drive" and is_auth:
                try:
                    if gdrive_mount_manager is None:
                        st.info("Mount helper not available in this environment.")
                    else:
                        status = gdrive_mount_manager.get_mount_status()
                        mounted = bool(status.get("mounted"))
                        mount_path = status.get("mount_path", "/mnt/gdrive")
                        st.markdown("### Google Drive Mount")
                        if not mounted:
                            if st.button("🔗 Mount Google Drive"):
                                success = gdrive_mount_manager.mount_google_drive()
                                # re-check status after attempt
                                status = gdrive_mount_manager.get_mount_status()
                                mounted = bool(status.get("mounted"))
                                if success and mounted:
                                    st.success(f"Mounted at {mount_path}")
                                    st.session_state.gdrive_mounted = True
                                    st.rerun()
                                else:
                                    err_detail = (
                                        gdrive_mount_manager.get_last_mount_error()
                                        if hasattr(gdrive_mount_manager, "get_last_mount_error")
                                        else None
                                    )
                                    if err_detail:
                                        st.error(f"Failed to mount Google Drive: {err_detail}")
                                    else:
                                        st.error("Failed to mount Google Drive. Check container logs (/var/log/rclone-mount.log).")
                        else:
                            st.success(f"✅ Mounted at {mount_path}")
                            if st.button("📤 Unmount Google Drive"):
                                if gdrive_mount_manager.unmount_google_drive():
                                    st.success("Unmounted Google Drive")
                                    st.session_state.gdrive_mounted = False
                                    st.rerun()
                                else:
                                    st.error("Failed to unmount Google Drive. Check container logs.")
                except Exception as e:
                    logger.debug("Mount manager error: %s", e)

            return selected_provider_name

    def render_display_settings(self):
        """Render the display settings in the sidebar."""
        st.subheader("Display Settings")
        per_page_options = [1, 5, 10, 20]
        st.selectbox(
            "Items per page",
            options=per_page_options,
            index=per_page_options.index(st.session_state.per_page),
            key="items_per_page",
            on_change=lambda: setattr(st.session_state, 'per_page', st.session_state.items_per_page)
        )

    def render_scan_options(self):
        """Render the scan options UI and return a ScanFilterOptions object."""
        st.subheader("Scan Options")

        # Similarity Detection Section
        with st.expander("🔍 Similarity Detection", expanded=True):
            st.markdown("**Configure how similar files should be to be considered duplicates:**")

            enable_similarity = st.checkbox(
                "Enable similarity-based detection",
                value=False,
                help="Find files that are similar but not necessarily identical"
            )

            if enable_similarity:
                similarity_threshold = st.select_slider(
                    "Similarity threshold",
                    options=[1.0, 0.99, 0.95, 0.90, 0.85, 0.80, 0.75, 0.70],
                    value=0.95,
                    format_func=lambda x: f"{x:.0%}" if x == 1.0 else f"{x:.0%}",
                    help="Higher values require more similarity to consider files as duplicates"
                )

                st.markdown("**Similarity methods to use:**")
                col1, col2 = st.columns(2)
                with col1:
                    enable_perceptual = st.checkbox(
                        "Visual similarity (images)",
                        value=True,
                        help="Compare images based on visual appearance"
                    )
                    enable_content = st.checkbox(
                        "Content similarity (text/binary)",
                        value=True,
                        help="Compare file content for text and binary files"
                    )
                with col2:
                    enable_image_structure = st.checkbox(
                        "Image structure similarity",
                        value=True,
                        help="Compare images based on structural features"
                    )
                    enable_filename = st.checkbox(
                        "Filename similarity",
                        value=False,
                        help="Consider files with similar names as potential duplicates"
                    )
            else:
                similarity_threshold = 1.0
                enable_perceptual = True
                enable_content = True
                enable_image_structure = True
                enable_filename = False

        # Advanced Filters Section
        with st.expander("⚙️ Advanced Filters", expanded=False):
            col1, col2 = st.columns(2)
            with col1:
                include_subfolders = st.checkbox(
                    "🔄 Include subfolders (recursive scan)",
                    value=True,
                    help="Scan all subfolders within the selected folder"
                )
                exclude_shortcuts = st.checkbox("Exclude shortcuts and symlinks", value=True)
                exclude_hidden = st.checkbox("Exclude hidden files", value=True)
            with col2:
                exclude_system = st.checkbox("Exclude system files", value=True)
                min_size = st.number_input("Minimum file size (KB)", min_value=0, value=0)
                max_size = st.number_input("Maximum file size (KB)", min_value=0, value=0)

        return ScanFilterOptions(
            exclude_shortcuts=exclude_shortcuts,
            exclude_hidden=exclude_hidden,
            exclude_system=exclude_system,
            min_size_kb=min_size,
            max_size_kb=max_size,
            include_subfolders=include_subfolders,
            similarity_threshold=similarity_threshold,
            enable_similarity_detection=enable_similarity,
            enable_perceptual_hash=enable_perceptual,
            enable_content_similarity=enable_content,
            enable_image_similarity=enable_image_structure,
            enable_filename_similarity=enable_filename
        )

    def render_scan_statistics(self, duplicates):
        """Render the scan statistics in the sidebar."""
        with st.sidebar:
            st.markdown("---")
            scan_options = getattr(st.session_state, 'scan_options', None)

            if scan_options and scan_options.enable_similarity_detection and scan_options.similarity_threshold < 1.0:
                st.subheader(f"Similarity Results ({scan_options.similarity_threshold:.0%})")
            else:
                st.subheader("Scan Results")

            total_groups = len(duplicates)
            total_duplicates = sum(len(group) for group in duplicates.values())
            total_files = total_duplicates
            duplicate_files = total_files - total_groups

            st.metric("Similar/Duplicate Groups", total_groups)
            st.metric("Total Files", total_files)
            st.metric("Duplicate Files", duplicate_files)

            if total_files > 0:
                savings_percentage = (duplicate_files / total_files) * 100
                st.metric("Potential Savings", f"{savings_percentage:.1f}%")

    @staticmethod
    def _format_group_size_summary(file_sizes):
        """Format size summary and savings text for a duplicate or similar group."""
        if not file_sizes:
            return "0.00 B each", "Total wasted space: 0.00 B"

        if len(set(file_sizes)) <= 1:
            unit_size = human_readable_size(file_sizes[0])
            wasted_space = human_readable_size(file_sizes[0] * max(len(file_sizes) - 1, 0))
            return f"{unit_size} each", f"Total wasted space: {wasted_space}"

        min_size = human_readable_size(min(file_sizes))
        max_size = human_readable_size(max(file_sizes))
        total_size = human_readable_size(sum(file_sizes))
        potential_savings = human_readable_size(sum(file_sizes) - max(file_sizes))
        return f"{min_size}–{max_size}, total {total_size}", f"Potential savings: {potential_savings}"

    def render_file_group(self, group_idx, files, storage_provider):
        """Render a single group of duplicate files using a DataFrame with custom row rendering."""
        selected_files = []

        # Calculate group statistics
        total_files_in_group = len(files)
        file_sizes = [int(storage_provider.get_file_info(f).get("size") or 0) for f in files]
        size_summary, savings_summary = self._format_group_size_summary(file_sizes)

        # Check if similarity detection was used
        scan_options = getattr(st.session_state, 'scan_options', None)
        similarity_info = ""
        if scan_options and scan_options.enable_similarity_detection and scan_options.similarity_threshold < 1.0:
            similarity_info = f" | 🔍 {scan_options.similarity_threshold:.0%} similarity"

        expander_header = f"🗂️ {'Similar' if similarity_info else 'Duplicate'} Group {group_idx + 1} - {total_files_in_group} files ({size_summary}) | 💾 {savings_summary}"

        with st.expander(expander_header, expanded=True):
            # Show similarity explanation for the first pair if using similarity detection
            if similarity_info and len(files) >= 2 and hasattr(storage_provider, 'get_similarity_explanation'):
                try:
                    explanation = storage_provider.get_similarity_explanation(files[0], files[1], scan_options)
                    # if explanation and explanation != "Identical files (same hash)":
                    if explanation:
                        st.info(f"**Similarity reason:** {explanation}")
                except Exception as e:
                    logger.debug(f"Error getting similarity explanation: {e}")

            # Create DataFrame for organization
            file_data = []
            for file_idx, file in enumerate(files, 1):
                file.update({'group_id': group_idx})  # Add group ID to file for reference
                file_data.append({
                    'index': file_idx,
                    'file': file,
                })

            df = pd.DataFrame(file_data)

            # Render each row using the existing file_item layout
            for _, row in df.iterrows():
                if self.render_file_item(row['index'], row['file'], storage_provider, total_files_in_group):
                    selected_files.append(row['file'])

        return selected_files

    def render_file_item(self, file_idx, file, storage_provider, total_files):
        """Render a single file item within a group."""
        file_info = storage_provider.get_file_info(file)
        file.update(file_info)  # Update file with additional info
        human_size = human_readable_size(file_info["size"])

        with st.container():
            col1, col2, col3 = st.columns([2, 4, 6])

            with col1:
                st.badge(f"📄 File #{file_idx}")
                group_id = file.get('group_id', '')
                selected = st.checkbox("Delete this file", key=f"delete-{group_id}-{file.get_id()}")

            with col2:
                storage_provider.preview_file(file)

            with col3:
                self.render_file_details(file, human_size, storage_provider, file_idx=file_idx)

            if file_idx < total_files:
                st.divider()

        return selected

    @staticmethod
    def _get_file_identity(file) -> str:
        """Return a stable identifier for a file across storage providers."""
        if hasattr(file, "get_id"):
            file_id = file.get_id()
            if file_id:
                return str(file_id)
        return str(file.get("id") or file.get("path") or "")

    def _remove_file_from_duplicates(self, file) -> None:
        """Remove a deleted or shortcut-replaced file from session_state.duplicates."""
        duplicates = getattr(st.session_state, "duplicates", None)
        if not duplicates:
            return

        target_identity = self._get_file_identity(file)
        group_idx = file.get("group_id")
        keys = list(duplicates.keys())
        candidate_keys = []
        if isinstance(group_idx, int) and 0 <= group_idx < len(keys):
            candidate_keys.append(keys[group_idx])
        candidate_keys.extend(k for k in keys if k not in candidate_keys)

        for key in candidate_keys:
            group_files = duplicates.get(key, [])
            remaining = [f for f in group_files if self._get_file_identity(f) != target_identity]
            if len(remaining) != len(group_files):
                if len(remaining) <= 1:
                    del duplicates[key]
                else:
                    duplicates[key] = remaining
                break

        st.session_state.duplicates = duplicates
        per_page = max(1, getattr(st.session_state, "per_page", 5))
        total_pages = max(1, (len(duplicates) + per_page - 1) // per_page)
        if getattr(st.session_state, "page", 0) >= total_pages:
            st.session_state.page = total_pages - 1

    def render_file_details(self, file, human_size, storage_provider, file_idx=None):
        """Render the details of a single file."""
        full_path = storage_provider.get_file_path(file)

        # Generate a deterministic unique key for each shortcut button across reruns
        stable_id = self._get_file_identity(file)
        path_hash = hashlib.sha1(full_path.encode("utf-8", errors="replace")).hexdigest()[:8]
        unique_parts = [
            stable_id,
            str(file.get('group_id', '')),
            str(file_idx) if file_idx is not None else '',
            path_hash,
        ]
        file_id = '_'.join(part for part in unique_parts if part)

        logger.debug(f"Generated unique shortcut key: shortcut_{file_id}")

        st.markdown(f"""
        <div style="margin: 0; line-height: 1.6;">
            <p style="margin-bottom: 10px; font-weight: bold; color: #1f2937; font-size: 16px;">📄 {file['name']}</p>
            <p style="margin-bottom: 10px; color: #6b7280; font-size: 12px; background-color: #f3f4f6; padding: 6px 10px; border-radius: 6px;">📁 {full_path}</p>
        </div>
        """, unsafe_allow_html=True)

        meta_col1, meta_col2 = st.columns(2)
        with meta_col1:
            st.markdown(f"**📏 Size:** {human_size}")
            st.markdown(f"**🏷️ Type:** {file['extension']}")
        with meta_col2:
            st.markdown(f"**📅 Created:** {file['created']}")
            st.markdown(f"**✏️ Modified:** {file['modified']}")

        # Actions section
        st.markdown("**Actions:**")
        actions_cols = []

        # Start with standard provider-specific extra info
        if hasattr(storage_provider, 'get_file_extra_info'):
            extra_info = storage_provider.get_file_extra_info(file)
            if extra_info.get('links'):
                actions_cols.extend([f"**[{link['text']}]({link['url']})**" for link in extra_info.get('links', [])])

        # Add shortcut button if applicable
        if st.button(
            "Create Shortcut",
            key=f"shortcut_{file_id}",
            help="Deletes this file and leaves a shortcut here pointing to the copy you keep.",
        ):
            self.open_shortcut_modal(storage_provider, file)

        # Display all actions in columns
        if actions_cols:
            cols = st.columns(len(actions_cols))
            for col, action in zip(cols, actions_cols):
                with col:
                    st.markdown(action)

    @st.dialog("Create Shortcut")
    def open_shortcut_modal(self, storage_provider, file):
        target_path = storage_provider.get_file_path(file)
        target_identity = self._get_file_identity(file)
        group_files = self.get_files_by_group(file.get('group_id'))
        cleaned_files = [
            f for f in group_files if self._get_file_identity(f) != target_identity
        ]
        if not cleaned_files:
            st.error("No other files found in this group to point the shortcut to.")
            return

        st.markdown(f"**{target_path}** will be deleted and replaced with a shortcut pointing to:")
        option_paths = [storage_provider.get_file_path(f) for f in cleaned_files]
        selected_idx = st.selectbox(
            "Select source file:",
            label_visibility='collapsed',
            options=list(range(len(cleaned_files))),
            format_func=lambda idx: option_paths[idx],
            key=f"shortcut_source_{file.get('group_id', '')}_{target_identity}",
        )
        source_file = (
            cleaned_files[selected_idx]
            if isinstance(selected_idx, int) and 0 <= selected_idx < len(cleaned_files)
            else None
        )

        if st.button("Create Shortcut", type="primary", key=f"confirm_shortcut_{target_identity}"):
            if not source_file:
                st.error("Please select a file to keep.")
                return
            if storage_provider.make_shortcut(source_file, file):
                self._remove_file_from_duplicates(file)
                st.success(f"Created shortcut for {file['name']}")
                st.rerun()  # This closes the dialog
            else:
                st.error(f"Failed to create shortcut for {file['name']}")

    def render_extra_info(self, file, storage_provider):
        """Render provider-specific extra information."""
        extra_info = storage_provider.get_file_extra_info(file)
        if extra_info.get('links'):
            st.markdown("**Actions:**")
            action_cols = st.columns(len(extra_info.get('links', [])))
            for col, link in zip(action_cols, extra_info.get('links', [])):
                with col:
                    st.markdown(f"**[{link['text']}]({link['url']})**")

    def render_pagination(self, total_groups, position="top"):
        """Render pagination controls.

        Args:
            total_groups (int): Total number of groups
            position (str): Position of pagination controls ("top" or "bottom")
        """
        total_pages = (total_groups + st.session_state.per_page - 1) // st.session_state.per_page

        col1, col2 = st.columns([1, 3])
        with col1:
            st.write(f"Page {st.session_state.page + 1} of {total_pages}")
        with col2:
            if st.session_state.page > 0:
                if st.button("Previous", key=f"prev_{position}"):
                    st.session_state.page -= 1
                    st.rerun()

            if st.session_state.page < total_pages - 1:
                if st.button("Next", key=f"next_{position}"):
                    st.session_state.page += 1
                    st.rerun()

    def handle_file_deletion(self, selected_files, duplicates, storage_provider):
        """Handle the deletion of selected files."""
        if not selected_files:
            return

        if st.button("Delete Selected Files"):
            # Check if any group would be completely deleted
            deletion_allowed = True
            for group_id, files in duplicates.items():
                selected_in_group = sum(1 for f in files if f in selected_files)
                if selected_in_group == len(files):
                    st.error(f"Cannot delete all files in Group {group_id}. At least one file must remain.")
                    deletion_allowed = False
                    break

            if deletion_allowed:
                if storage_provider.delete_files(selected_files):
                    st.success(f"Deleted {len(selected_files)} files.")

                    # Update duplicates
                    for group_id, files in list(duplicates.items()):
                        duplicates[group_id] = [f for f in files if f not in selected_files]
                        if not duplicates[group_id] or len(duplicates[group_id]) == 1:
                            del duplicates[group_id]

                    st.session_state.duplicates = duplicates
                    st.rerun()
                else:
                    st.error("Failed to delete some files. Please check permissions.")

    def run(self):
        """Main method to run the Streamlit app."""
        st.title("Duplicate File Finder")

        providers = get_storage_providers()
        provider_info = get_provider_info()

        selected_provider_name = self.render_sidebar(providers, provider_info)
        if not selected_provider_name:
            return

        selected_provider = providers[selected_provider_name]
        st.session_state.selected_provider = selected_provider

        # Move authentication check to session state to avoid multiple checks once authenticated
        if not getattr(st.session_state, 'is_authenticated', False):
            st.session_state.is_authenticated = selected_provider.authenticate()

        if not st.session_state.is_authenticated:
            st.warning(f"Authentication required for {selected_provider_name}")
            if selected_provider.name != "Google Drive":
                return

        directory_widget = selected_provider.get_directory_input_widget()
        if directory_widget is None:
            return

        directory = directory_widget
        if not directory:
            st.warning("Please enter a directory to scan.")
            return

        scan_options = self.render_scan_options()
        # Store scan options in session state for later use
        st.session_state.scan_options = scan_options

        # scan_options is now a ScanFilterOptions object
        if st.button("Scan for Duplicates", type="primary"):
            st.divider()
            progress_bar = None
            status_text = None
            try:
                # Create progress tracking
                progress_bar = st.progress(0)
                status_text = st.empty()

                def update_progress(progress, status=""):
                    clamped = (
                        float(progress)
                        if isinstance(progress, (int, float))
                        and not isinstance(progress, bool)
                        and math.isfinite(progress)
                        else 0.0
                    )
                    progress_bar.progress(max(0.0, min(1.0, clamped)))
                    if status:
                        status_text.text(status)

                with st.spinner("Scanning for duplicates..."):
                    st.session_state.duplicates = selected_provider.scan_directory(
                        directory,
                        scan_options,
                        update_progress=update_progress,
                    )

                if st.session_state.duplicates:
                    total_duplicates = sum(len(group) for group in st.session_state.duplicates.values())
                    st.success(selected_provider.get_scan_success_msg(
                        len(st.session_state.duplicates),
                        total_duplicates
                    ))
            except (NoDuplicateException, NoFileFoundException) as e:
                st.info(str(e))
                st.session_state.duplicates = None
            except Exception as e:
                st.error(f"Error during scan")
                st.error("Please check the logs for more details.")
                logger.error("Scan failed with error: %s", str(e), exc_info=True)
                st.session_state.duplicates = None
            finally:
                if progress_bar is not None:
                    progress_bar.empty()
                if status_text is not None:
                    status_text.empty()


        if st.session_state.duplicates:
            self.render_scan_statistics(st.session_state.duplicates)
            self.display_file_groups(st.session_state.duplicates, selected_provider)

    def get_files_by_group(self, group_id):
        """Get files by group ID."""
        duplicates_map = getattr(st.session_state, 'duplicates', None)
        if not duplicates_map:
            logger.warning("No duplicates found in session state.")
            return []

        duplicates = list(duplicates_map.values())
        if not duplicates or not isinstance(group_id, int) or not (0 <= group_id < len(duplicates)):
            logger.warning("No duplicate group available for group_id=%s.", group_id)
            return []

        logger.debug(duplicates)
        return duplicates[group_id]

    def display_file_groups(self, duplicates, storage_provider):
        """Display the duplicate file groups with pagination."""
        st.divider()
        st.header("Duplicate Files")
        if not duplicates:
            st.write("No duplicates to display.")
            return

        groups = list(duplicates.values())
        total_groups = len(groups)

        # Top pagination
        self.render_pagination(total_groups, "top")

        selected_files = []
        start_idx = st.session_state.page * st.session_state.per_page
        end_idx = min(start_idx + st.session_state.per_page, total_groups)

        for group_idx in range(start_idx, end_idx):
            selected = self.render_file_group(group_idx, groups[group_idx], storage_provider)
            selected_files.extend(selected)
            st.markdown("<br>", unsafe_allow_html=True)

        # Bottom pagination
        st.divider()
        self.render_pagination(total_groups, "bottom")

        self.handle_file_deletion(selected_files, duplicates, storage_provider)

def run_app():
    """Entry point for the Streamlit application."""
    app = DuplicateFinderUI()
    app.run()
