#!/usr/bin/env python3
import logging
import platform
import sys
import traceback

import click

from cli.questions import ask_library_questions
from core.c_handler import CHandler
from core.constants import PR_FOOTER, SUCCESS_MODIFIED_FILES
from core.cpp_handler import CppHandler
from core.file_modifications import update_rust_properties
from core.fortran_handler import FortranHandler
from core.git_operations import GitManager
from core.github_auth import get_github_token_via_gh_cli, get_github_token_via_oauth
from core.go_handler import (
    AmbiguousImportPathError,
    GoHandler,
    GoModuleResolutionError,
    detect_import_path,
    resolve_go_module,
    validate_import_path,
)
from core.library_paths import check_header_layout
from core.library_utils import (
    clone_and_analyze_repository,
    detect_library_type_from_analysis,
    validate_cmake_targets_for_type,
)
from core.models import Language, LibraryConfig, LibraryType, normalize_github_url
from core.rust_handler import RustLibraryHandler
from core.subprocess_utils import run_ce_install_command
from core.ui_utils import (
    display_authentication_warning,
)

INCLUDE_PATH_HINT = (
    "   💡 Hint: if the headers are not in the repository's include/ directory, pass "
    "--include-path <dir> (relative to the repository root, '.' for the root).\n"
    "   💡 If the headers have to be installed by the build (e.g. with CMake), this is not a "
    "header-only library: use --type packaged-headers or --package-install instead."
)


def create_single_version_config(config: LibraryConfig, version: str) -> LibraryConfig:
    """Create a new config with a single version from a multi-version config"""
    config_dict = config.model_dump()
    config_dict["version"] = version
    return LibraryConfig(**config_dict)


def process_cpp_library(
    config: LibraryConfig,
    github_token: str | None = None,
    verify: bool = False,
    dry_run: bool = False,
    debug: bool = False,
    install_test: bool = False,
    build_test: str = "auto",
    keep_temp: bool = False,
    yes: bool = False,
) -> bool:
    """Process a C++ library addition"""
    click.echo(f"\nProcessing C++ library: {config.library_id} v{config.version}")

    with GitManager(github_token, debug=debug, keep_temp=keep_temp, dry_run=dry_run) as git_mgr:
        click.echo("Cloning repositories...")
        main_repo_path, infra_repo_path = git_mgr.clone_repositories()

        # Create feature branches
        branch_name = f"add-cpp-{config.library_id}-{config.version}".replace(".", "-")
        infra_branch = f"{branch_name}-infra"
        main_branch = f"{branch_name}-main"
        git_mgr.create_branch(infra_repo_path, infra_branch)
        git_mgr.create_branch(main_repo_path, main_branch)

        # Handle C++ specific operations
        click.echo("Running ce_install to add C++ library...")
        cpp_handler = CppHandler(infra_repo_path, main_repo_path, debug=debug)

        try:
            nightly_method = config.get_nightly_method()
            nightly = nightly_method is not None

            # Add library to libraries.yaml
            library_id = cpp_handler.add_library(config)
            if not library_id:
                click.echo("❌ Failed to add library to libraries.yaml", err=True)
                return False

            # Generate C++ properties
            click.echo("Generating C++ properties...")
            if not cpp_handler.generate_properties(
                library_id,
                config.version,
                str(config.github_url) if config.github_url else None,
                config.include_path,
                nightly=nightly,
            ):
                click.echo("❌ Failed to generate C++ properties", err=True)
                return False

            if nightly_method and not cpp_handler.move_to_nightly(
                library_id, config.version, nightly_method
            ):
                click.echo("❌ Failed to move the library to the nightly section", err=True)
                return False

            click.echo("✓ Modified libraries.yaml and generated properties")

            # Check library paths
            if install_test:
                # Run install test if requested (non-Windows only)
                if platform.system() == "Windows":
                    click.echo("\n⚠️  Install test is not supported on Windows")
                else:
                    click.echo("\n🧪 Running install test...")
                    if not cpp_handler.run_install_test(
                        library_id, config.version, nightly=nightly
                    ):
                        click.echo("❌ Install test failed. Aborting.", err=True)
                        click.echo(INCLUDE_PATH_HINT, err=True)
                        return False
                    click.echo("✓ Install test passed")
            else:
                # Just check paths without installing
                click.echo("\n🔍 Checking library paths...")
                if not cpp_handler.check_library_paths(library_id, config.version, nightly=nightly):
                    click.echo("❌ Path check failed. Aborting.", err=True)
                    return False
                click.echo("✓ Path check passed")

            # Run build test based on mode
            should_build_test = build_test.lower()
            is_auto_mode = should_build_test == "auto"

            if should_build_test != "no":
                # Skip build test for header-only libraries (no cmake)
                if is_auto_mode and config.library_type == LibraryType.HEADER_ONLY:
                    if debug:
                        click.echo("\n🔍 Skipping build test for header-only library")
                elif platform.system() == "Windows":
                    if should_build_test == "yes":
                        click.echo("\n⚠️  Build test is not supported on Windows")
                else:
                    available, msg = cpp_handler.is_build_test_available()
                    if not available:
                        if should_build_test == "yes":
                            click.echo(f"\n❌ {msg}", err=True)
                            return False
                        # Auto mode: silently skip if no compiler
                    else:
                        click.echo(f"\n🔨 Running build test... ({msg})")
                        build_result = cpp_handler.run_build_test(
                            library_id, config.version, nightly=nightly
                        )
                        if not build_result.success:
                            click.echo("❌ Build test failed.", err=True)
                            if build_result.staging_dir:
                                git_mgr.keep_temp = True
                                click.echo(
                                    f"   Build directory: {build_result.staging_dir}",
                                    err=True,
                                )
                            if is_auto_mode:
                                click.echo(
                                    "   💡 Hint: Use --build-test=no to skip build testing "
                                    "if this failure is expected.",
                                    err=True,
                                )
                            click.echo("Aborting.", err=True)
                            return False
                        click.echo("✓ Build test passed")
                        if build_result.artifacts:
                            click.echo("  Artifacts produced:")
                            click.echo(f"  {build_result.get_artifact_summary()}")
                        if build_result.link_verification:
                            click.echo("  Link library verification:")
                            click.echo(f"  {build_result.get_link_verification_summary()}")
                            if build_result.missing_links:
                                click.echo(
                                    f"  ⚠️  Missing: {', '.join(build_result.missing_links)}",
                                    err=True,
                                )
                                if build_result.staging_dir:
                                    git_mgr.keep_temp = True
                                    click.echo(
                                        f"   Build directory: {build_result.staging_dir}",
                                        err=True,
                                    )
                                click.echo(
                                    "   💡 Hint: If this library produces both static and"
                                    " shared artifacts, try --type=static or --type=shared"
                                    " to select the correct one.",
                                    err=True,
                                )
                                click.echo("Aborting.", err=True)
                                return False

            # Show diffs if verify or dry_run flag is set
            if verify or dry_run:
                click.echo("\n" + "=" * 60)
                click.echo("CHANGES TO BE COMMITTED:")
                click.echo("=" * 60)

                click.echo(f"\n📁 Repository: {GitManager.CE_INFRA_REPO}")
                click.echo("-" * 60)
                infra_diff = git_mgr.get_diff(infra_repo_path)
                if infra_diff:
                    click.echo(infra_diff)
                else:
                    click.echo("No changes detected")

                click.echo(f"\n📁 Repository: {GitManager.CE_MAIN_REPO}")
                click.echo("-" * 60)
                main_diff = git_mgr.get_diff(main_repo_path)
                if main_diff:
                    click.echo(main_diff)
                else:
                    click.echo("No changes detected")

                click.echo("\n" + "=" * 60)

                # Exit early if dry-run mode
                if dry_run:
                    click.echo("\n🔍 Dry run complete - no changes committed.")
                    return True

                if not yes and not click.confirm("\nDo you want to proceed with these changes?"):
                    click.echo("Changes cancelled.")
                    return False

            # Commit changes
            commit_msg = f"Add C++ library {config.library_id} v{config.version}"

            infra_committed = git_mgr.commit_changes(infra_repo_path, commit_msg)
            main_committed = git_mgr.commit_changes(main_repo_path, commit_msg)

            if not infra_committed and not main_committed:
                click.echo("⚠️  Library version already exists - no changes to commit.")
                return True

            if github_token:
                # Only proceed with pushing and PRs if we have commits
                if infra_committed or main_committed:
                    # Push branches and create PRs
                    click.echo("\nPushing branches...")
                    if infra_committed:
                        git_mgr.push_branch(infra_repo_path, infra_branch)
                    if main_committed:
                        git_mgr.push_branch(main_repo_path, main_branch)

                    click.echo("\nCreating pull requests...")
                    pr_body = (
                        f"This PR adds the C++ library **{config.library_id}** "
                        f"version {config.version} to Compiler Explorer.\n\n"
                    )
                    pr_body += f"- GitHub URL: {config.github_url}\n"
                    library_type = config.library_type.value if config.library_type else "Unknown"
                    if library_type != "Unknown":
                        pr_body += f"- Library Type: {library_type}"

                    if infra_committed:
                        infra_pr_body = pr_body + PR_FOOTER
                        infra_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_INFRA_REPO, infra_branch, commit_msg, infra_pr_body
                        )
                        click.echo("\n✓ Created PR:")
                        click.echo(f"  - Infra: {infra_pr_url}")

                    if main_committed:
                        main_pr_body = pr_body
                        if infra_committed:
                            main_pr_body += f"\n\nRelated PR: {infra_pr_url}"
                        main_pr_body += PR_FOOTER

                        main_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_MAIN_REPO,
                            main_branch,
                            commit_msg,
                            main_pr_body,
                        )
                        if not infra_committed:
                            click.echo("\n✓ Created PR:")
                        click.echo(f"  - Main: {main_pr_url}")
                else:
                    click.echo("\n⚠️  No changes to push - skipping PR creation.")
            else:
                display_authentication_warning()
                return False
            return True

        except Exception as e:
            click.echo(f"\n❌ Error processing C++ library: {e}", err=True)
            raise


def process_rust_library(
    config: LibraryConfig,
    github_token: str | None = None,
    verify: bool = False,
    dry_run: bool = False,
    debug: bool = False,
    build_test: str = "auto",
    keep_temp: bool = False,
    yes: bool = False,
) -> bool:
    """Process a Rust library addition"""
    click.echo(f"\nProcessing Rust crate: {config.name} v{config.version}")

    with GitManager(github_token, debug=debug, keep_temp=keep_temp, dry_run=dry_run) as git_mgr:
        click.echo("Cloning repositories...")
        main_repo_path, infra_repo_path = git_mgr.clone_repositories()

        # Create feature branches
        branch_name = f"add-rust-{config.name}-{config.version}".replace(".", "-")
        infra_branch = f"{branch_name}-infra"
        main_branch = f"{branch_name}-main"
        git_mgr.create_branch(infra_repo_path, infra_branch)
        git_mgr.create_branch(main_repo_path, main_branch)

        # Handle Rust-specific operations
        click.echo("Running ce_install to add crate...")
        rust_handler = RustLibraryHandler(infra_repo_path, debug=debug)

        try:
            libraries_yaml_path, new_props_content = rust_handler.process_rust_library(config)
            click.echo(f"✓ Modified {libraries_yaml_path.name}")

            # Run build test based on mode
            should_build_test = build_test.lower()
            is_auto_mode = should_build_test == "auto"

            if should_build_test != "no":
                if platform.system() == "Windows":
                    if should_build_test == "yes":
                        click.echo("\n⚠️  Build test is not supported on Windows")
                else:
                    available, msg = rust_handler.is_build_test_available()
                    if not available:
                        if should_build_test == "yes":
                            click.echo(f"\n❌ {msg}", err=True)
                            return False
                        # Auto mode: silently skip if no compiler
                    else:
                        click.echo(f"\n🔨 Running Rust build test... ({msg})")
                        build_result = rust_handler.run_build_test(config.name, config.version)
                        if not build_result.success:
                            click.echo("❌ Build test failed.", err=True)
                            if build_result.staging_dir:
                                git_mgr.keep_temp = True
                                click.echo(
                                    f"   Build directory: {build_result.staging_dir}",
                                    err=True,
                                )
                            if is_auto_mode:
                                click.echo(
                                    "   💡 Hint: Use --build-test=no to skip build testing "
                                    "if this failure is expected.",
                                    err=True,
                                )
                            click.echo("Aborting.", err=True)
                            return False
                        click.echo("✓ Build test passed")
                        if build_result.artifacts:
                            click.echo("  Artifacts produced:")
                            click.echo(f"  {build_result.get_artifact_summary()}")

            # Update main repo with new properties
            click.echo("Updating rust.amazon.properties...")
            props_file = update_rust_properties(main_repo_path, new_props_content)
            click.echo(f"✓ Modified {props_file.name}")

            # Show diffs if verify or dry_run flag is set
            if verify or dry_run:
                click.echo("\n" + "=" * 60)
                click.echo("CHANGES TO BE COMMITTED:")
                click.echo("=" * 60)

                click.echo(f"\n📁 Repository: {GitManager.CE_INFRA_REPO}")
                click.echo("-" * 60)
                infra_diff = git_mgr.get_diff(infra_repo_path)
                if infra_diff:
                    click.echo(infra_diff)
                else:
                    click.echo("No changes detected")

                click.echo(f"\n📁 Repository: {GitManager.CE_MAIN_REPO}")
                click.echo("-" * 60)
                main_diff = git_mgr.get_diff(main_repo_path)
                if main_diff:
                    click.echo(main_diff)
                else:
                    click.echo("No changes detected")

                click.echo("\n" + "=" * 60)

                # Exit early if dry-run mode
                if dry_run:
                    click.echo("\n🔍 Dry run complete - no changes committed.")
                    return True

                if not yes and not click.confirm("\nDo you want to proceed with these changes?"):
                    click.echo("Changes cancelled.")
                    return False

            # Commit changes
            commit_msg = f"Add Rust crate {config.name} v{config.version}"

            infra_committed = git_mgr.commit_changes(infra_repo_path, commit_msg)
            main_committed = git_mgr.commit_changes(main_repo_path, commit_msg)

            if not infra_committed and not main_committed:
                click.echo("⚠️  Crate version already exists - no changes to commit.")
                return True

            if github_token:
                # Push branches and create PRs
                click.echo("\nPushing branches...")
                if infra_committed:
                    git_mgr.push_branch(infra_repo_path, infra_branch)
                if main_committed:
                    git_mgr.push_branch(main_repo_path, main_branch)

                click.echo("\nCreating pull requests...")
                pr_body = (
                    f"This PR adds the Rust crate **{config.name}** "
                    f"version {config.version} to Compiler Explorer."
                )

                if infra_committed:
                    infra_pr_body = pr_body + PR_FOOTER
                    infra_pr_url = git_mgr.create_pull_request(
                        GitManager.CE_INFRA_REPO, infra_branch, commit_msg, infra_pr_body
                    )
                    click.echo("\n✓ Created PR:")
                    click.echo(f"  - Infra: {infra_pr_url}")

                if main_committed:
                    main_pr_body = pr_body
                    if infra_committed:
                        main_pr_body += f"\n\nRelated PR: {infra_pr_url}"
                    main_pr_body += PR_FOOTER

                    main_pr_url = git_mgr.create_pull_request(
                        GitManager.CE_MAIN_REPO,
                        main_branch,
                        commit_msg,
                        main_pr_body,
                    )
                    if not infra_committed:
                        click.echo("\n✓ Created PR:")
                    click.echo(f"  - Main: {main_pr_url}")
            else:
                display_authentication_warning()
                return False
            return True

        except Exception as e:
            click.echo(f"\n❌ Error processing Rust library: {e}", err=True)
            raise


def process_c_library(
    config: LibraryConfig,
    github_token: str | None = None,
    verify: bool = False,
    dry_run: bool = False,
    debug: bool = False,
    install_test: bool = False,
    build_test: str = "auto",
    keep_temp: bool = False,
    yes: bool = False,
) -> bool:
    """Process a C library addition"""
    click.echo(f"\nProcessing C library: {config.library_id} v{config.version}")

    with GitManager(github_token, debug=debug, keep_temp=keep_temp, dry_run=dry_run) as git_mgr:
        click.echo("Cloning repositories...")
        main_repo_path, infra_repo_path = git_mgr.clone_repositories()

        # Create feature branches
        branch_name = f"add-c-{config.library_id}-{config.version}".replace(".", "-")
        infra_branch = f"{branch_name}-infra"
        main_branch = f"{branch_name}-main"
        git_mgr.create_branch(infra_repo_path, infra_branch)
        git_mgr.create_branch(main_repo_path, main_branch)

        # Handle C specific operations
        click.echo("Running ce_install to add C library...")
        c_handler = CHandler(infra_repo_path, main_repo_path, debug=debug)

        try:
            # Add library to libraries.yaml
            library_id = c_handler.add_library(config)
            if not library_id:
                click.echo("❌ Failed to add library to libraries.yaml", err=True)
                return False

            # Generate C properties
            click.echo("Generating C properties...")
            if not c_handler.generate_properties(
                library_id,
                config.version,
                str(config.github_url) if config.github_url else None,
                config.include_path,
            ):
                click.echo("❌ Failed to generate C properties", err=True)
                return False

            click.echo("✓ Modified libraries.yaml and generated properties")

            # Check library paths
            click.echo("\n🔍 Checking library paths...")
            if not c_handler.check_library_paths(library_id, config.version):
                click.echo("❌ Path check failed. Aborting.", err=True)
                return False
            click.echo("✓ Path check passed")

            # Run build test based on mode
            should_build_test = build_test.lower()
            is_auto_mode = should_build_test == "auto"

            if should_build_test != "no":
                # Skip build test for header-only libraries (no cmake)
                if is_auto_mode and config.library_type == LibraryType.HEADER_ONLY:
                    if debug:
                        click.echo("\n🔍 Skipping build test for header-only library")
                elif platform.system() == "Windows":
                    if should_build_test == "yes":
                        click.echo("\n⚠️  Build test is not supported on Windows")
                else:
                    available, msg = c_handler.is_build_test_available()
                    if not available:
                        if should_build_test == "yes":
                            click.echo(f"\n❌ {msg}", err=True)
                            return False
                        # Auto mode: silently skip if no compiler
                    else:
                        click.echo(f"\n🔨 Running build test... ({msg})")
                        build_result = c_handler.run_build_test(library_id, config.version)
                        if not build_result.success:
                            click.echo("❌ Build test failed.", err=True)
                            if build_result.staging_dir:
                                git_mgr.keep_temp = True
                                click.echo(
                                    f"   Build directory: {build_result.staging_dir}",
                                    err=True,
                                )
                            if is_auto_mode:
                                click.echo(
                                    "   💡 Hint: Use --build-test=no to skip build testing "
                                    "if this failure is expected.",
                                    err=True,
                                )
                            click.echo("Aborting.", err=True)
                            return False
                        click.echo("✓ Build test passed")
                        if build_result.artifacts:
                            click.echo("  Artifacts produced:")
                            click.echo(f"  {build_result.get_artifact_summary()}")
                        if build_result.link_verification:
                            click.echo("  Link library verification:")
                            click.echo(f"  {build_result.get_link_verification_summary()}")
                            if build_result.missing_links:
                                click.echo(
                                    f"  ⚠️  Missing: {', '.join(build_result.missing_links)}",
                                    err=True,
                                )
                                if build_result.staging_dir:
                                    git_mgr.keep_temp = True
                                    click.echo(
                                        f"   Build directory: {build_result.staging_dir}",
                                        err=True,
                                    )
                                click.echo(
                                    "   💡 Hint: If this library produces both static and"
                                    " shared artifacts, try --type=static or --type=shared"
                                    " to select the correct one.",
                                    err=True,
                                )
                                click.echo("Aborting.", err=True)
                                return False

            # Show diffs if verify or dry_run flag is set
            if verify or dry_run:
                click.echo("\n" + "=" * 60)
                click.echo("CHANGES TO BE COMMITTED:")
                click.echo("=" * 60)

                click.echo(f"\n📁 Repository: {GitManager.CE_INFRA_REPO}")
                click.echo("-" * 60)
                infra_diff = git_mgr.get_diff(infra_repo_path)
                if infra_diff:
                    click.echo(infra_diff)
                else:
                    click.echo("No changes detected")

                click.echo(f"\n📁 Repository: {GitManager.CE_MAIN_REPO}")
                click.echo("-" * 60)
                main_diff = git_mgr.get_diff(main_repo_path)
                if main_diff:
                    click.echo(main_diff)
                else:
                    click.echo("No changes detected")

                click.echo("\n" + "=" * 60)

                # Exit early if dry-run mode
                if dry_run:
                    click.echo("\n🔍 Dry run complete - no changes committed.")
                    return True

                if not yes and not click.confirm("\nDo you want to proceed with these changes?"):
                    click.echo("Changes cancelled.")
                    return False

            # Commit changes
            commit_msg = f"Add C library {config.library_id} v{config.version}"

            infra_committed = git_mgr.commit_changes(infra_repo_path, commit_msg)
            main_committed = git_mgr.commit_changes(main_repo_path, commit_msg)

            if not infra_committed and not main_committed:
                click.echo("⚠️  Library version already exists - no changes to commit.")
                return True

            if github_token:
                # Only proceed with pushing and PRs if we have commits
                if infra_committed or main_committed:
                    # Push branches and create PRs
                    click.echo("\nPushing branches...")
                    if infra_committed:
                        git_mgr.push_branch(infra_repo_path, infra_branch)
                    if main_committed:
                        git_mgr.push_branch(main_repo_path, main_branch)

                    click.echo("\nCreating pull requests...")
                    pr_body = (
                        f"This PR adds the C library **{config.library_id}** "
                        f"version {config.version} to Compiler Explorer.\n\n"
                    )
                    pr_body += f"- GitHub URL: {config.github_url}\n"
                    library_type = config.library_type.value if config.library_type else "Unknown"
                    if library_type != "Unknown":
                        pr_body += f"- Library Type: {library_type}"

                    if infra_committed:
                        infra_pr_body = pr_body + PR_FOOTER
                        infra_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_INFRA_REPO, infra_branch, commit_msg, infra_pr_body
                        )
                        click.echo("\n✓ Created PR:")
                        click.echo(f"  - Infra: {infra_pr_url}")

                    if main_committed:
                        main_pr_body = pr_body
                        if infra_committed:
                            main_pr_body += f"\n\nRelated PR: {infra_pr_url}"
                        main_pr_body += PR_FOOTER

                        main_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_MAIN_REPO,
                            main_branch,
                            commit_msg,
                            main_pr_body,
                        )
                        if not infra_committed:
                            click.echo("\n✓ Created PR:")
                        click.echo(f"  - Main: {main_pr_url}")
                else:
                    click.echo("\n⚠️  No changes to push - skipping PR creation.")
            else:
                display_authentication_warning()
                return False
            return True

        except Exception as e:
            click.echo(f"\n❌ Error processing C library: {e}", err=True)
            raise


def process_top_rust_crates(
    github_token: str | None = None,
    verify: bool = False,
    dry_run: bool = False,
    debug: bool = False,
    keep_temp: bool = False,
    yes: bool = False,
) -> bool:
    """Process adding the top 100 Rust crates"""
    click.echo("\nProcessing top 100 Rust crates...")
    click.echo("⚠️  This will add a large number of crates to Compiler Explorer.")

    if not yes and not click.confirm("Do you want to proceed?"):
        click.echo("Operation cancelled.")
        return False

    with GitManager(github_token, debug=debug, keep_temp=keep_temp, dry_run=dry_run) as git_mgr:
        click.echo("Cloning repositories...")
        main_repo_path, infra_repo_path = git_mgr.clone_repositories()

        # Create feature branches
        branch_name = "add-top-100-rust-crates"
        infra_branch = f"{branch_name}-infra"
        main_branch = f"{branch_name}-main"
        git_mgr.create_branch(infra_repo_path, infra_branch)
        git_mgr.create_branch(main_repo_path, main_branch)

        try:
            # Use existing RustLibraryHandler for setup and properties generation
            click.echo("Setting up ce_install environment...")
            rust_handler = RustLibraryHandler(infra_repo_path, debug=debug)
            rust_handler.setup_ce_install()

            # Run ce_install add-top-rust-crates command
            click.echo("Running ce_install to add top 100 Rust crates...")
            result = run_ce_install_command(
                ["add-top-rust-crates"], cwd=infra_repo_path, debug=debug
            )

            if result.returncode != 0:
                click.echo("❌ Failed to add top Rust crates", err=True)
                click.echo(f"Error: {result.stderr}", err=True)
                return False

            click.echo("✓ Successfully added top 100 Rust crates to libraries.yaml")

            # Generate Rust properties using existing handler
            click.echo("Generating Rust properties...")
            new_props_content = rust_handler.generate_rust_props()

            # Update main repo with new properties
            click.echo("Updating rust.amazon.properties...")
            props_file = update_rust_properties(main_repo_path, new_props_content)
            click.echo(f"✓ Modified {props_file.name}")

            # Show diffs if verify or dry_run flag is set
            if verify or dry_run:
                click.echo("\n" + "=" * 60)
                click.echo("CHANGES TO BE COMMITTED:")
                click.echo("=" * 60)

                click.echo(f"\n📁 Repository: {GitManager.CE_INFRA_REPO}")
                click.echo("-" * 60)
                infra_diff = git_mgr.get_diff(infra_repo_path)
                if infra_diff:
                    # Truncate very long diffs
                    if len(infra_diff) > 5000:
                        lines = infra_diff.split("\n")
                        click.echo("\n".join(lines[:50]))
                        click.echo(f"\n... [Diff truncated - {len(lines)-50} more lines] ...")
                    else:
                        click.echo(infra_diff)
                else:
                    click.echo("No changes detected")

                click.echo(f"\n📁 Repository: {GitManager.CE_MAIN_REPO}")
                click.echo("-" * 60)
                main_diff = git_mgr.get_diff(main_repo_path)
                if main_diff:
                    # Truncate very long diffs
                    if len(main_diff) > 5000:
                        lines = main_diff.split("\n")
                        click.echo("\n".join(lines[:50]))
                        click.echo(f"\n... [Diff truncated - {len(lines)-50} more lines] ...")
                    else:
                        click.echo(main_diff)
                else:
                    click.echo("No changes detected")

                click.echo("\n" + "=" * 60)

                # Exit early if dry-run mode
                if dry_run:
                    click.echo("\n🔍 Dry run complete - no changes committed.")
                    return True

                if not yes and not click.confirm("\nDo you want to proceed with these changes?"):
                    click.echo("Changes cancelled.")
                    return False

            # Commit changes
            commit_msg = "Add top 100 Rust crates to Compiler Explorer"

            infra_committed = git_mgr.commit_changes(infra_repo_path, commit_msg)
            main_committed = git_mgr.commit_changes(main_repo_path, commit_msg)

            if not infra_committed and not main_committed:
                click.echo("⚠️  No changes to commit.")
                return True

            if github_token:
                # Only proceed with pushing and PRs if we have commits
                if infra_committed or main_committed:
                    # Push branches and create PRs
                    click.echo("\nPushing branches...")
                    if infra_committed:
                        git_mgr.push_branch(infra_repo_path, infra_branch)
                    if main_committed:
                        git_mgr.push_branch(main_repo_path, main_branch)

                    click.echo("\nCreating pull requests...")
                    pr_body = (
                        "This PR adds the **top 100 Rust crates** to Compiler Explorer.\n\n"
                        "This bulk addition includes the most popular crates from crates.io "
                        "to provide better library support for Rust users."
                    )

                    if infra_committed:
                        infra_pr_body = pr_body + PR_FOOTER
                        infra_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_INFRA_REPO, infra_branch, commit_msg, infra_pr_body
                        )
                        click.echo("\n✓ Created PR:")
                        click.echo(f"  - Infra: {infra_pr_url}")

                    if main_committed:
                        main_pr_body = pr_body
                        if infra_committed:
                            main_pr_body += f"\n\nRelated PR: {infra_pr_url}"
                        main_pr_body += PR_FOOTER

                        main_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_MAIN_REPO,
                            main_branch,
                            commit_msg,
                            main_pr_body,
                        )
                        if not infra_committed:
                            click.echo("\n✓ Created PR:")
                        click.echo(f"  - Main: {main_pr_url}")
                else:
                    click.echo("\n⚠️  No changes to push - skipping PR creation.")
            else:
                display_authentication_warning()
                return False
            return True

        except Exception as e:
            click.echo(f"\n❌ Error processing top Rust crates: {e}", err=True)
            raise


def process_fortran_library(
    config: LibraryConfig,
    github_token: str | None = None,
    verify: bool = False,
    dry_run: bool = False,
    debug: bool = False,
    build_test: str = "auto",
    keep_temp: bool = False,
    yes: bool = False,
) -> bool:
    """Process a Fortran library addition"""
    click.echo(f"\nProcessing Fortran library: {config.library_id or 'unknown'} v{config.version}")

    with GitManager(github_token, debug=debug, keep_temp=keep_temp, dry_run=dry_run) as git_mgr:
        click.echo("Cloning repositories...")
        main_repo_path, infra_repo_path = git_mgr.clone_repositories()

        library_name = config.library_id or FortranHandler.suggest_library_id_static(
            config.github_url
        )
        branch_name = f"add-fortran-{library_name}-{config.version}".replace(".", "-")
        infra_branch = f"{branch_name}-infra"
        main_branch = f"{branch_name}-main"
        git_mgr.create_branch(infra_repo_path, infra_branch)
        git_mgr.create_branch(main_repo_path, main_branch)

        click.echo("Running ce_install to add Fortran library...")
        fortran_handler = FortranHandler(infra_repo_path, main_repo_path, debug=debug)

        try:
            library_id = fortran_handler.add_library(config)
            if not library_id:
                click.echo("❌ Failed to add library to libraries.yaml", err=True)
                return False

            click.echo("Updating fortran.amazon.properties...")
            config.library_id = library_id
            if not fortran_handler.update_fortran_properties(library_id, config):
                click.echo("❌ Failed to update Fortran properties", err=True)
                return False

            click.echo(SUCCESS_MODIFIED_FILES)

            # Run build test based on mode
            should_build_test = build_test.lower()
            is_auto_mode = should_build_test == "auto"

            if should_build_test != "no":
                if platform.system() == "Windows":
                    if should_build_test == "yes":
                        click.echo("\n⚠️  Build test is not supported on Windows")
                else:
                    available, msg = fortran_handler.is_build_test_available()
                    if not available:
                        if should_build_test == "yes":
                            click.echo(f"\n❌ {msg}", err=True)
                            return False
                        # Auto mode: silently skip if no compiler
                    else:
                        click.echo(f"\n🔨 Running Fortran build test... ({msg})")
                        build_result = fortran_handler.run_build_test(library_id, config.version)
                        if not build_result.success:
                            click.echo("❌ Build test failed.", err=True)
                            if build_result.staging_dir:
                                git_mgr.keep_temp = True
                                click.echo(
                                    f"   Build directory: {build_result.staging_dir}",
                                    err=True,
                                )
                            if is_auto_mode:
                                click.echo(
                                    "   💡 Hint: Use --build-test=no to skip build testing "
                                    "if this failure is expected.",
                                    err=True,
                                )
                            click.echo("Aborting.", err=True)
                            return False
                        click.echo("✓ Build test passed")
                        if build_result.artifacts:
                            click.echo("  Artifacts produced:")
                            click.echo(f"  {build_result.get_artifact_summary()}")

            # Show diffs if verify or dry_run flag is set
            if verify or dry_run:
                click.echo("\n" + "=" * 60)
                click.echo("CHANGES TO BE COMMITTED:")
                click.echo("=" * 60)

                click.echo(f"\n📁 Repository: {GitManager.CE_INFRA_REPO}")
                click.echo("-" * 60)
                infra_diff = git_mgr.get_diff(infra_repo_path)
                if infra_diff:
                    click.echo(infra_diff)
                else:
                    click.echo("No changes detected")

                click.echo(f"\n📁 Repository: {GitManager.CE_MAIN_REPO}")
                click.echo("-" * 60)
                main_diff = git_mgr.get_diff(main_repo_path)
                if main_diff:
                    click.echo(main_diff)
                else:
                    click.echo("No changes detected")

                click.echo("\n" + "=" * 60)

                # Exit early if dry-run mode
                if dry_run:
                    click.echo("\n🔍 Dry run complete - no changes committed.")
                    return True

                if not yes and not click.confirm("\nDo you want to proceed with these changes?"):
                    click.echo("Changes cancelled.")
                    return False

            commit_msg = f"Add Fortran library {library_id} v{config.version}"

            infra_committed = git_mgr.commit_changes(infra_repo_path, commit_msg)
            main_committed = git_mgr.commit_changes(main_repo_path, commit_msg)

            if not infra_committed and not main_committed:
                click.echo("⚠️  Library version already exists - no changes to commit.")
                return True

            if github_token:
                # Only proceed with pushing and PRs if we have commits
                if infra_committed or main_committed:
                    # Push branches and create PRs
                    click.echo("\nPushing branches...")
                    if infra_committed:
                        git_mgr.push_branch(infra_repo_path, infra_branch)
                    if main_committed:
                        git_mgr.push_branch(main_repo_path, main_branch)

                    click.echo("\nCreating pull requests...")
                    pr_body = (
                        f"This PR adds the Fortran library **{library_id}** "
                        f"version {config.version} to Compiler Explorer.\n\n"
                    )
                    pr_body += f"- GitHub URL: {config.github_url}\n"
                    pr_body += "- Package Manager: FPM (Fortran Package Manager)"

                    if infra_committed:
                        infra_pr_body = pr_body + PR_FOOTER
                        infra_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_INFRA_REPO, infra_branch, commit_msg, infra_pr_body
                        )
                        click.echo("\n✓ Created PR:")
                        click.echo(f"  - Infra: {infra_pr_url}")

                    if main_committed:
                        main_pr_body = pr_body
                        if infra_committed:
                            main_pr_body += f"\n\nRelated PR: {infra_pr_url}"
                        main_pr_body += PR_FOOTER

                        main_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_MAIN_REPO,
                            main_branch,
                            commit_msg,
                            main_pr_body,
                        )
                        if not infra_committed:
                            click.echo("\n✓ Created PR:")
                        click.echo(f"  - Main: {main_pr_url}")
                else:
                    click.echo("\n⚠️  No changes to push - skipping PR creation.")
            else:
                display_authentication_warning()
                return False
            return True

        except Exception as e:
            click.echo(f"\n❌ Error processing Fortran library: {e}", err=True)
            raise


def resolve_import_path(module: str, version: str, import_path: str | None) -> str | None:
    """Check a given import path, or detect the one to use; raises GoModuleResolutionError."""
    click.echo("Checking module structure...")
    if import_path:
        validate_import_path(module, version, import_path)
        click.echo(f"Using import path {import_path}")
        return import_path

    detected = detect_import_path(module, version)
    if detected:
        click.echo(f"No package at the module root, using the only candidate {detected}")
    else:
        click.echo("Root package is importable")
    return detected


def process_go_library(
    config: LibraryConfig,
    github_token: str | None = None,
    verify: bool = False,
    dry_run: bool = False,
    debug: bool = False,
    build_test: str = "auto",
    keep_temp: bool = False,
    yes: bool = False,
) -> bool:
    """Process a Go library addition"""
    click.echo(
        f"\nProcessing Go module: {config.module} ({config.library_id or 'auto'}) {config.version}"
    )

    if config.module:
        click.echo("Resolving module path...")
        try:
            resolved_module, resolved_import = resolve_go_module(
                config.module, config.get_primary_version()
            )
        except GoModuleResolutionError as e:
            click.echo(f"Error: {e}", err=True)
            return False
        if resolved_module != config.module:
            click.echo(f"Using module path {resolved_module} (entered: {config.module})")
            config.import_path = config.import_path or resolved_import
            config.module = resolved_module
            config.library_id = GoHandler.suggest_library_id_static(resolved_module)

        try:
            config.import_path = resolve_import_path(
                config.module, config.get_primary_version(), config.import_path
            )
        except AmbiguousImportPathError as e:
            click.echo(f"Error: {e}", err=True)
            click.echo("Pass --import-path with the one to build.", err=True)
            return False
        except GoModuleResolutionError as e:
            click.echo(f"Error: {e}", err=True)
            return False

    with GitManager(github_token, debug=debug, keep_temp=keep_temp, dry_run=dry_run) as git_mgr:
        click.echo("Cloning repositories...")
        main_repo_path, infra_repo_path = git_mgr.clone_repositories()

        library_name = config.library_id or GoHandler.suggest_library_id_static(config.module)
        branch_name = f"add-go-{library_name}-{config.version}".replace(".", "-")
        infra_branch = f"{branch_name}-infra"
        main_branch = f"{branch_name}-main"
        git_mgr.create_branch(infra_repo_path, infra_branch)
        git_mgr.create_branch(main_repo_path, main_branch)

        click.echo("Adding Go library...")
        go_handler = GoHandler(infra_repo_path, main_repo_path, debug=debug)

        try:
            library_id = go_handler.add_library(config)
            if not library_id:
                click.echo("Failed to add library to libraries.yaml", err=True)
                return False

            click.echo("Updating go.amazon.properties...")
            config.library_id = library_id
            if not go_handler.update_go_properties(library_id, config):
                click.echo("Failed to update Go properties", err=True)
                return False

            click.echo(SUCCESS_MODIFIED_FILES)

            # Run build test based on mode
            should_build_test = build_test.lower()
            is_auto_mode = should_build_test == "auto"

            if should_build_test != "no":
                if platform.system() == "Windows":
                    if should_build_test == "yes":
                        click.echo("\nBuild test is not supported on Windows")
                else:
                    available, msg = go_handler.is_build_test_available()
                    if not available:
                        if should_build_test == "yes":
                            click.echo(f"\n{msg}", err=True)
                            return False
                        # Auto mode: silently skip if no compiler
                    else:
                        click.echo(f"\nRunning Go build test... ({msg})")
                        build_result = go_handler.run_build_test(library_id, config.version)
                        if not build_result.success:
                            click.echo("Build test failed.", err=True)
                            if build_result.staging_dir:
                                git_mgr.keep_temp = True
                                click.echo(
                                    f"   Build directory: {build_result.staging_dir}",
                                    err=True,
                                )
                            if is_auto_mode:
                                click.echo(
                                    "   Hint: Use --build-test=no to skip build testing "
                                    "if this failure is expected.",
                                    err=True,
                                )
                            click.echo("Aborting.", err=True)
                            return False
                        click.echo("Build test passed")
                        if build_result.artifacts:
                            click.echo("  Artifacts produced:")
                            click.echo(f"  {build_result.get_artifact_summary()}")

            # Show diffs if verify or dry_run flag is set
            if verify or dry_run:
                click.echo("\n" + "=" * 60)
                click.echo("CHANGES TO BE COMMITTED:")
                click.echo("=" * 60)

                click.echo(f"\nRepository: {GitManager.CE_INFRA_REPO}")
                click.echo("-" * 60)
                infra_diff = git_mgr.get_diff(infra_repo_path)
                if infra_diff:
                    click.echo(infra_diff)
                else:
                    click.echo("No changes detected")

                click.echo(f"\nRepository: {GitManager.CE_MAIN_REPO}")
                click.echo("-" * 60)
                main_diff = git_mgr.get_diff(main_repo_path)
                if main_diff:
                    click.echo(main_diff)
                else:
                    click.echo("No changes detected")

                click.echo("\n" + "=" * 60)

                # Exit early if dry-run mode
                if dry_run:
                    click.echo("\nDry run complete - no changes committed.")
                    return True

                if not yes and not click.confirm("\nDo you want to proceed with these changes?"):
                    click.echo("Changes cancelled.")
                    return False

            commit_msg = f"Add Go library {library_id} {config.version}"

            infra_committed = git_mgr.commit_changes(infra_repo_path, commit_msg)
            main_committed = git_mgr.commit_changes(main_repo_path, commit_msg)

            if not infra_committed and not main_committed:
                click.echo("Library version already exists - no changes to commit.")
                return True

            if github_token:
                # Only proceed with pushing and PRs if we have commits
                if infra_committed or main_committed:
                    # Push branches and create PRs
                    click.echo("\nPushing branches...")
                    if infra_committed:
                        git_mgr.push_branch(infra_repo_path, infra_branch)
                    if main_committed:
                        git_mgr.push_branch(main_repo_path, main_branch)

                    click.echo("\nCreating pull requests...")
                    pr_body = (
                        f"This PR adds the Go library **{library_id}** "
                        f"(module: `{config.module}`) "
                        f"version {config.version} to Compiler Explorer.\n\n"
                    )
                    pr_body += f"- Go module: {config.module}\n"
                    pr_body += "- Build type: gomod"

                    if infra_committed:
                        infra_pr_body = pr_body + PR_FOOTER
                        infra_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_INFRA_REPO, infra_branch, commit_msg, infra_pr_body
                        )
                        click.echo("\nCreated PR:")
                        click.echo(f"  - Infra: {infra_pr_url}")

                    if main_committed:
                        main_pr_body = pr_body
                        if infra_committed:
                            main_pr_body += f"\n\nRelated PR: {infra_pr_url}"
                        main_pr_body += PR_FOOTER

                        main_pr_url = git_mgr.create_pull_request(
                            GitManager.CE_MAIN_REPO,
                            main_branch,
                            commit_msg,
                            main_pr_body,
                        )
                        if not infra_committed:
                            click.echo("\nCreated PR:")
                        click.echo(f"  - Main: {main_pr_url}")
                else:
                    click.echo("\nNo changes to push - skipping PR creation.")
            else:
                display_authentication_warning()
                return False
            return True

        except Exception as e:
            click.echo(f"\nError processing Go library: {e}", err=True)
            raise


def process_library(
    config: LibraryConfig,
    github_token: str | None,
    verify: bool,
    dry_run: bool,
    debug: bool,
    install_test: bool,
    build_test: str,
    keep_temp: bool,
    yes: bool,
) -> bool:
    """Add one library version with its language's process function; False if it failed"""
    if config.is_rust():
        return process_rust_library(
            config, github_token, verify, dry_run, debug, build_test, keep_temp, yes
        )
    if config.language == Language.C:
        return process_c_library(
            config,
            github_token,
            verify,
            dry_run,
            debug,
            install_test,
            build_test,
            keep_temp,
            yes,
        )
    if config.language == Language.CPP:
        return process_cpp_library(
            config,
            github_token,
            verify,
            dry_run,
            debug,
            install_test,
            build_test,
            keep_temp,
            yes,
        )
    if config.language == Language.FORTRAN:
        return process_fortran_library(
            config, github_token, verify, dry_run, debug, build_test, keep_temp, yes
        )
    if config.is_go():
        return process_go_library(
            config, github_token, verify, dry_run, debug, build_test, keep_temp, yes
        )
    click.echo("\n⚠️  This language is not yet implemented.")
    click.echo("Currently only Rust, C, C++, Fortran, and Go library additions are supported.")
    return False


@click.command()
@click.option("--debug", is_flag=True, help="Enable debug mode")
@click.option("--github-token", envvar="GITHUB_TOKEN", help="GitHub token for creating PRs")
@click.option("--oauth", is_flag=True, help="Authenticate via browser using GitHub OAuth")
@click.option("--verify", is_flag=True, help="Show git diff of changes before committing")
@click.option("--dry-run", is_flag=True, help="Preview changes without committing or creating PRs")
@click.option("--install-test", is_flag=True, help="Test library installation (non-Windows only)")
@click.option(
    "--build-test",
    type=click.Choice(["auto", "yes", "no"], case_sensitive=False),
    default="auto",
    help="Build test mode: auto (run if compiler available), yes (force), no (skip)",
)
@click.option("--keep-temp", is_flag=True, help="Keep temporary directories for debugging")
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation prompts")
@click.option("--top-rust-crates", is_flag=True, help="Add the top 100 Rust crates")
@click.option(
    "--lang",
    type=click.Choice(["c", "c++", "rust", "fortran", "go"], case_sensitive=False),
    help="Language for the library",
)
@click.option("--lib", help="Library name (for Rust) or GitHub URL (for other languages)")
@click.option("--ver", help="Library version (comma-separated for multiple versions)")
@click.option(
    "--type",
    type=click.Choice(
        ["header-only", "packaged-headers", "static", "shared", "cshared"], case_sensitive=False
    ),
    help="Library type (for C/C++ libraries)",
)
@click.option(
    "--package-install",
    is_flag=True,
    help=(
        "Use CMake package installation for headers "
        "(automatic for packaged-headers, optional for others)"
    ),
)
@click.option(
    "--import-path",
    help="Go import path override (for modules where root package isn't importable)",
)
@click.option(
    "--include-path",
    help=(
        "Header directory relative to the repository root, if not include/ "
        "(use '.' for the root; C/C++ only)"
    ),
)
@click.option("--force", is_flag=True, help="Override cmake target validation warnings/errors")
def main(
    debug: bool,
    github_token: str | None,
    oauth: bool,
    verify: bool,
    dry_run: bool,
    install_test: bool,
    build_test: str,
    keep_temp: bool,
    yes: bool,
    top_rust_crates: bool,
    lang: str | None,
    lib: str | None,
    ver: str | None,
    type: str | None,
    package_install: bool,
    import_path: str | None,
    include_path: str | None,
    force: bool,
):
    """CLI tool to add libraries to Compiler Explorer"""
    if debug:
        logging.basicConfig(level=logging.DEBUG, format="[%(levelname)s] %(name)s: %(message)s")

    click.echo("Welcome to CE Library Wizard!")
    click.echo("This tool will help you add a new library to Compiler Explorer.\n")

    try:
        # Try to get GitHub token if not provided
        if not github_token:
            # First try GitHub CLI
            github_token = get_github_token_via_gh_cli()
            if github_token:
                click.echo("✅ Using GitHub CLI authentication")
            elif oauth:
                # Only try OAuth if explicitly requested
                github_token = get_github_token_via_oauth()
                if not github_token:
                    click.echo("❌ Failed to authenticate. Exiting.", err=True)
                    sys.exit(1)

        # Handle top rust crates flag
        if top_rust_crates:
            if not process_top_rust_crates(github_token, verify, dry_run, debug, keep_temp, yes):
                sys.exit(1)
            return

        # If all parameters provided, skip interactive questions
        if lang and lib and ver:
            # Map language strings to enum values
            lang_map = {
                "c": Language.C,
                "c++": Language.CPP,
                "rust": Language.RUST,
                "fortran": Language.FORTRAN,
                "go": Language.GO,
            }

            language = lang_map[lang.lower()]

            if language == Language.RUST:
                config = LibraryConfig(language=language, name=lib, version=ver)
            elif language == Language.GO:
                config = LibraryConfig(
                    language=language,
                    module=lib,
                    version=ver,
                    import_path=import_path,
                )
                config.library_id = GoHandler.suggest_library_id_static(lib)
            else:
                # For non-Rust/Go, lib should be a GitHub URL
                lib = normalize_github_url(lib)
                config = LibraryConfig(
                    language=language, github_url=lib, version=ver, include_path=include_path
                )

                # For C, C++, and Fortran, we need to set library_id
                if language == Language.C:
                    config.library_id = CHandler.suggest_library_id_static(lib)
                elif language == Language.CPP:
                    config.library_id = CppHandler.suggest_library_id_static(lib)
                elif language == Language.FORTRAN:
                    config.library_id = FortranHandler.suggest_library_id_static(lib)

                # For C/C++ with GitHub URL: analyze repository
                analysis = None
                clone_success = False
                if language in (Language.C, Language.CPP):
                    click.echo("Analyzing repository...")
                    clone_success, analysis = clone_and_analyze_repository(lib)

                # Store detected check_file from analysis
                if analysis and analysis.get("check_file"):
                    config.check_file = analysis["check_file"]

                # Auto-detect library type if not specified (for C/C++ with GitHub URL)
                if not type and language in (Language.C, Language.CPP):
                    if analysis is not None and clone_success:
                        is_valid, library_type_value = detect_library_type_from_analysis(analysis)
                        if is_valid and library_type_value:
                            config.library_type = LibraryType(library_type_value)
                            click.echo(f"Auto-detected library type: {config.library_type.value}")
                            # Inform user if both static and shared artifacts are present
                            artifacts = analysis.get("library_artifacts", [])
                            has_static = any(a.endswith(".a") for a in artifacts)
                            has_shared = any(a.endswith(".so") or ".so." in a for a in artifacts)
                            if has_static and has_shared:
                                static_arts = [a for a in artifacts if a.endswith(".a")]
                                shared_arts = [
                                    a for a in artifacts if a.endswith(".so") or ".so." in a
                                ]
                                click.echo(
                                    f"  Note: Both static ({', '.join(static_arts)})"
                                    f" and shared ({', '.join(shared_arts)})"
                                    f" artifacts detected."
                                )
                                click.echo(
                                    "  Use --type=static or --type=shared" " to choose explicitly."
                                )
                    if not config.library_type:
                        click.echo("Could not detect library type, defaulting to packaged-headers")
                        config.library_type = LibraryType.PACKAGED_HEADERS

                # Set library type if provided
                if type:
                    type_map = {
                        "header-only": LibraryType.HEADER_ONLY,
                        "packaged-headers": LibraryType.PACKAGED_HEADERS,
                        "static": LibraryType.STATIC,
                        "shared": LibraryType.SHARED,
                        "cshared": LibraryType.CSHARED,
                    }
                    config.library_type = type_map[type.lower()]
                    click.echo(f"✓ Using specified library type: {config.library_type.value}")

                # Validate cmake targets against type (auto-detected or explicit)
                if analysis is not None and analysis.get("cmake_targets") and config.library_type:
                    is_ok, message = validate_cmake_targets_for_type(analysis, config.library_type)
                    if is_ok:
                        if message:
                            click.echo(f"  {message}")
                    else:
                        if force:
                            click.echo(f"  {message} (continuing due to --force)")
                        else:
                            click.echo(f"  {message}", err=True)
                            click.echo("Use --force to override this check.", err=True)
                            exit(1)

                # Set package install based on type and flag
                if config.library_type in (
                    LibraryType.PACKAGED_HEADERS,
                    LibraryType.STATIC,
                    LibraryType.SHARED,
                    LibraryType.CSHARED,
                ):
                    config.package_install = True
                    click.echo(
                        f"✓ Using CMake package installation"
                        f" (default for {config.library_type.value})"
                    )
                elif package_install:
                    config.package_install = True
                    click.echo("✓ Using CMake package installation")

                # Headers used straight from the repository must be where the properties point
                if analysis is not None and clone_success and not config.package_install:
                    layout_errors = check_header_layout(analysis, config.include_path)
                    if layout_errors:
                        for error in layout_errors:
                            click.echo(f"❌ {error}", err=True)
                        click.echo(INCLUDE_PATH_HINT, err=True)
                        exit(1)

                config.validate_versions_and_exit_on_missing()
        else:
            # Interactive mode
            config = ask_library_questions()

        if debug:
            click.echo("\nLibrary Configuration:")
            click.echo(config.model_dump_json(indent=2))

        # Handle multi-version processing
        if config.is_multi_version():
            versions = config.get_versions()
            click.echo(f"\n🔢 Processing {len(versions)} versions: {', '.join(versions)}")

            failed = False
            for i, version in enumerate(versions, 1):
                click.echo(f"\n--- Processing version {i}/{len(versions)}: {version} ---")
                single_config = create_single_version_config(config, version)
                if not process_library(
                    single_config,
                    github_token,
                    verify,
                    dry_run,
                    debug,
                    install_test,
                    build_test,
                    keep_temp,
                    yes,
                ):
                    failed = True
            if failed:
                sys.exit(1)
        elif not process_library(
            config,
            github_token,
            verify,
            dry_run,
            debug,
            install_test,
            build_test,
            keep_temp,
            yes,
        ):
            sys.exit(1)

    except (KeyboardInterrupt, click.exceptions.Abort):
        click.echo("\n\nCancelled by user.")
        sys.exit(130)
    except Exception as e:
        if debug:
            traceback.print_exc()
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
