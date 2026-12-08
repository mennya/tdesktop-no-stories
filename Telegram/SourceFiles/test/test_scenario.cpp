/*
This file is part of Telegram Desktop,
the official desktop application for the Telegram messaging service.

For license and copyright information please follow this link:
https://github.com/telegramdesktop/tdesktop/blob/master/LEGAL
*/
#if defined _DEBUG || defined TDESKTOP_RELEASE_TEST_HARNESS

#include "test/test_runner.h"
#ifdef TDESKTOP_FORK_FEATURE_ACCEPTANCE
#include "tests/fork_feature_acceptance.h"
#endif

namespace Test {

// Per-task overlay slot: an automated test overlay replaces this whole file
// with a scenario using the helper catalog and contracts in test/README.md.
// The repository copy must stay a no-op.
void SetupScenario(not_null<Runner*> runner) {
#ifdef TDESKTOP_FORK_FEATURE_ACCEPTANCE
	SetupForkFeatureAcceptance(runner);
#endif
}

} // namespace Test

#endif // _DEBUG || TDESKTOP_RELEASE_TEST_HARNESS
