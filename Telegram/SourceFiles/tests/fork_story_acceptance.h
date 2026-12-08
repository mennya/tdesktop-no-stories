#pragma once

namespace Main {
class Session;
} // namespace Main

class UserData;

namespace Test {
class Runner;

// Composed after the real offline Account/Session/window fixture is ready.
// All work runs as runner stages, never while this function is composing them.
void AppendForkStoryAcceptance(
	not_null<Runner*> runner,
	Fn<Main::Session*()> session,
	Fn<UserData*()> peer,
	Fn<QString()> skipReason,
	Fn<void(const char*, bool)> record,
	Fn<void(const char*, bool)> control);

} // namespace Test
