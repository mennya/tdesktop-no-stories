# Test-only full-application fixture; never part of a production configuration.
option(TDESKTOP_FORK_FEATURE_ACCEPTANCE "Compile the offline fork acceptance scenario." OFF)
if (TDESKTOP_FORK_FEATURE_ACCEPTANCE)
    if (NOT WIN32 OR NOT TDESKTOP_API_TEST OR NOT TDESKTOP_RELEASE_TEST_HARNESS
        OR DESKTOP_APP_ENABLE_LTO)
        message(FATAL_ERROR "Fork feature acceptance requires Windows, test credentials, the Release test harness and LTO disabled; never enable it for production.")
    endif()
    target_compile_definitions(Telegram PRIVATE TDESKTOP_FORK_FEATURE_ACCEPTANCE)
    execute_process(COMMAND git -C "${CMAKE_SOURCE_DIR}" rev-parse HEAD
        OUTPUT_VARIABLE fork_acceptance_source_sha OUTPUT_STRIP_TRAILING_WHITESPACE
        RESULT_VARIABLE fork_acceptance_git_result)
    string(LENGTH "${fork_acceptance_source_sha}" fork_acceptance_sha_length)
    if (NOT fork_acceptance_git_result EQUAL 0 OR NOT fork_acceptance_sha_length EQUAL 40
        OR NOT fork_acceptance_source_sha MATCHES "^[0-9a-f]+$")
        message(FATAL_ERROR "Feature acceptance requires an exact Git source commit.")
    endif()
    set_source_files_properties(${src_loc}/tests/fork_feature_acceptance.cpp PROPERTIES
        COMPILE_DEFINITIONS "TDESKTOP_FORK_ACCEPTANCE_SOURCE_SHA=\"${fork_acceptance_source_sha}\"")
    nice_target_sources(Telegram ${src_loc}
    PRIVATE
        tests/fork_feature_acceptance.cpp
        tests/fork_feature_acceptance.h
        tests/fork_story_acceptance.cpp
        tests/fork_story_acceptance.h
    )
endif()
