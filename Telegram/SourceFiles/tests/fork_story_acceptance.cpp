// Actual offline Account/Data/Dialogs/Profile/Menu/paint paths, not a model UI.
#include "tests/fork_story_acceptance.h"

#if !defined(TDESKTOP_RELEASE_TEST_HARNESS) || !defined(TDESKTOP_FORK_FEATURE_ACCEPTANCE)
#error The fork Story acceptance fixture must never be compiled into production.
#endif

#include "test/test_runner.h"
#include "test/test_widgets.h"
#include "base/unique_qptr.h"
#include "core/application.h"
#include "data/data_session.h"
#include "data/data_stories.h"
#include "data/data_story.h"
#include "data/data_user.h"
#include "dialogs/dialogs_key.h"
#include "dialogs/dialogs_widget.h"
#include "dialogs/ui/dialogs_stories_list.h"
#include "history/history.h"
#include "history/view/history_view_top_bar_widget.h"
#include "info/profile/info_profile_top_bar.h"
#include "info/profile/info_profile_top_bar_action_button.h"
#include "info/profile/info_profile_widget.h"
#include "lang/lang_keys.h"
#include "main/main_session.h"
#include "mainwindow.h"
#include "ui/widgets/buttons.h"
#include "ui/widgets/menu/menu_add_action_callback.h"
#include "ui/widgets/menu/menu_add_action_callback_factory.h"
#include "ui/widgets/menu/menu_item_base.h"
#include "ui/widgets/popup_menu.h"
#include "window/window_controller.h"
#include "window/window_peer_menu.h"
#include "window/window_session_controller.h"

#include <QtCore/QDateTime>
#include <QtCore/QPointer>
#include <QtCore/QVector>
#include <QtGui/QImage>
#include <QtGui/QPixmap>

#include <algorithm>
#include <memory>
#include <vector>

namespace Test {
namespace {

using ProfileTopBar = Info::Profile::TopBar;

struct CapturedMenu {
	base::unique_qptr<Ui::PopupMenu> widget;
	std::vector<QPointer<Ui::Menu::ItemBase>> actions;
};

struct StoryState {
	QPointer<ProfileTopBar> profile;
	QImage plainUserpic;
	QImage storyUserpic;
	CapturedMenu dialogsMenu;
	CapturedMenu profileMenu;
	CapturedMenu selfMenu;
	Main::Session *owner = nullptr;
	UserData *peer = nullptr;
	crl::time changedAt = 0;
	bool wasContact = false;
	bool fixture = false;
	bool dialogs = false;
	bool context = false;
	bool profileHidden = false;
	bool noRing = false;
	bool normalUserpic = false;
	bool selfProfile = false;
	bool selfHistoryAbsentBeforeClick = false;
	bool liveSource = false;
	bool live = false;
};

[[nodiscard]] Window::SessionController *Controller(Main::Session *session) {
	const auto window = Core::App().activePrimaryWindow();
	const auto controller = window ? window->sessionController() : nullptr;
	return (controller && &controller->session() == session) ? controller : nullptr;
}

[[nodiscard]] QWidget *WindowWidget() {
	const auto window = Core::App().activePrimaryWindow();
	return window ? window->widget().get() : nullptr;
}

[[nodiscard]] ProfileTopBar *FindProfile(not_null<PeerData*> peer) {
	const auto window = WindowWidget();
	if (!window) return nullptr;
	for (const auto bar : FindAll<ProfileTopBar>(window)) {
		const auto state = bar->forkStoryAcceptanceSnapshot();
		if (bar->isVisible() && state.peer == peer && state.profileSource
			&& state.userpicButton && state.userpicGeometry.isValid()) {
			return bar;
		}
	}
	return nullptr;
}

[[nodiscard]] HistoryView::TopBarWidget *FindVisibleHistoryBar(not_null<PeerData*> peer) {
	const auto window = WindowWidget();
	if (!window) return nullptr;
	for (const auto bar : FindAll<HistoryView::TopBarWidget>(window)) {
		if (bar->isVisible() && !bar->rect().isEmpty() && bar->forkAcceptancePeer() == peer) {
			return bar;
		}
	}
	return nullptr;
}

[[nodiscard]] Info::Profile::TopBarActionButton *FindMessageAction(not_null<ProfileTopBar*> bar) {
	for (const auto button : FindAll<Info::Profile::TopBarActionButton>(bar)) {
		if (button->accessibleName() == tr::lng_profile_action_short_message(tr::now)
			&& ReadButtonState(button).usable() && !button->rect().isEmpty()) {
			return button;
		}
	}
	return nullptr;
}

// This goes through the same TL -> Data::Stories store -> peer update stream
// as a received story source. It contains no media/network/account identifier.
void ApplyUnreadStory(not_null<UserData*> peer) {
	const auto now = int(QDateTime::currentSecsSinceEpoch());
	auto items = QVector<MTPStoryItem>();
	items.push_back(MTP_storyItemSkipped(
		MTP_flags(MTPDstoryItemSkipped::Flag()),
		MTP_int(101), MTP_int(now - 30), MTP_int(now + 3600)));
	const MTPPeerStories data = MTP_peerStories(
		MTP_flags(MTPDpeerStories::Flag::f_max_read_id),
		MTP_peerUser(MTP_long(peerToUser(peer->id).bare)),
		MTP_int(0), MTP_vector<MTPStoryItem>(items));
	peer->owner().stories().apply(peer, &data);
}

[[nodiscard]] bool ApplyLiveStory(not_null<UserData*> peer) {
	const auto now = int(QDateTime::currentSecsSinceEpoch());
	auto items = QVector<MTPStoryItem>();
	items.push_back(MTP_storyItem(
		MTP_flags(MTPDstoryItem::Flag::f_public),
		MTP_int(102), MTP_int(now - 30), MTPPeer(), MTPStoryFwdHeader(),
		MTP_int(now + 3600), MTPstring(), MTPVector<MTPMessageEntity>(),
		MTP_messageMediaVideoStream(
			MTP_flags(MTPDmessageMediaVideoStream::Flag::f_rtmp_stream),
			MTP_inputGroupCall(MTP_long(910101), MTP_long(910102))),
		MTPVector<MTPMediaArea>(), MTPVector<MTPPrivacyRule>(), MTPStoryViews(),
		MTPReaction(), MTPVector<MTPint>(), MTPDocument()));
	const MTPPeerStories data = MTP_peerStories(
		MTP_flags(MTPDpeerStories::Flag::f_max_read_id),
		MTP_peerUser(MTP_long(peerToUser(peer->id).bare)),
		MTP_int(0), MTP_vector<MTPStoryItem>(items));
	auto &stories = peer->owner().stories();
	stories.apply(peer, &data);
	const auto source = stories.source(peer->id);
	const auto item = stories.lookup({ peer->id, 102 });
	return source && source->hasVideoStream && peer->hasActiveVideoStream()
		&& item && (*item)->call() && ranges::any_of(source->ids, [](const auto &id) {
			return id.id == 102 && id.videoStream;
		});
}

[[nodiscard]] QImage UserpicFrame(not_null<ProfileTopBar*> bar) {
	const auto state = bar->forkStoryAcceptanceSnapshot();
	const auto clip = state.userpicGeometry.adjusted(-8, -8, 8, 8)
		.intersected(bar->rect());
	return clip.isEmpty() ? QImage() : bar->grab(clip).toImage()
		.convertToFormat(QImage::Format_ARGB32_Premultiplied);
}

[[nodiscard]] bool HasUserpicDetails(const QImage &image) {
	if (image.isNull()) return false;
	// An opaque empty profile background is not a painted avatar. Inspect the
	// inner picture region, excluding the story-outline band and its background.
	const auto inner = QRect(image.width() / 4, image.height() / 4,
		image.width() / 2, image.height() / 2);
	if (inner.isEmpty()) return false;
	const auto first = image.pixel(inner.topLeft());
	for (auto y = inner.top(); y <= inner.bottom(); ++y) {
		for (auto x = inner.left(); x <= inner.right(); ++x) {
			if (qAlpha(image.pixel(x, y)) && image.pixel(x, y) != first) return true;
		}
	}
	return false;
}

[[nodiscard]] bool OutlineBandChanged(const QImage &before, const QImage &after) {
	if (before.isNull() || before.size() != after.size()) return false;
	const auto band = std::max(1, int(8 * before.devicePixelRatio()));
	for (auto y = 0; y != before.height(); ++y) {
		for (auto x = 0; x != before.width(); ++x) {
			if (x >= band && x < before.width() - band
				&& y >= band && y < before.height() - band) {
				continue;
			}
			if (before.pixel(x, y) != after.pixel(x, y)) return true;
		}
	}
	return false;
}

[[nodiscard]] Window::PeerMenuCallback AddAction(CapturedMenu &menu) {
	const auto add = Ui::Menu::CreateAddActionCallback(menu.widget);
	return Window::PeerMenuCallback([&menu, add](
			Ui::Menu::MenuCallback::Args &&args) -> Ui::Menu::ItemBase* {
		const auto item = add(std::move(args));
		if (item) menu.actions.emplace_back(item);
		return item;
	});
}

void PrepareMenu(CapturedMenu &menu) {
	menu.widget = base::make_unique_q<Ui::PopupMenu>(WindowWidget());
	menu.actions.clear();
}

[[nodiscard]] bool NoStoryActions(const CapturedMenu &menu, bool requireActions = true) {
	if (!menu.widget) return false;
	const auto forbidden = {
		tr::lng_story_post_button(tr::now),
		tr::lng_story_drafts_button(tr::now),
		tr::lng_stories_archive_button(tr::now),
		tr::lng_story_add_button(tr::now),
	};
	auto actualItems = 0;
	for (const auto &action : menu.actions) {
		if (!action) return false;
		if (action->isSeparator()) continue;
		++actualItems;
		for (const auto &label : forbidden) {
			if (action->text() == label) return false;
		}
	}
	return !requireActions || actualItems > 0;
}

[[nodiscard]] bool Settled(const std::shared_ptr<StoryState> &state) {
	return crl::now() - state->changedAt >= 150;
}

} // namespace

void AppendForkStoryAcceptance(
		not_null<Runner*> runner,
		Fn<Main::Session*()> session,
		Fn<UserData*()> peer,
		Fn<QString()> skipReason,
		Fn<void(const char*, bool)> record,
		Fn<void(const char*, bool)> control) {
	const auto state = std::make_shared<StoryState>();
	runner->onFinish([=] {
		state->dialogsMenu.widget = nullptr;
		state->profileMenu.widget = nullptr;
		state->selfMenu.widget = nullptr;
		state->profile = nullptr;
	});
	runner->add({
		.name = u"fork stories: actual empty profile baseline"_q,
		.skipReason = skipReason,
		.run = [=] {
			state->owner = session();
			state->peer = peer();
			if (!state->owner || !state->peer) return;
			state->wasContact = state->peer->isContact();
			state->peer->setIsContact(true);
			state->owner->data().stories().apply(state->peer, nullptr);
			if (const auto controller = Controller(state->owner)) {
				controller->showPeerInfo(state->peer);
			}
			state->changedAt = crl::now();
		},
		.until = [=] {
			return state->peer && Settled(state) && FindProfile(state->peer);
		},
		.then = [=] {
			state->profile = FindProfile(state->peer);
			state->plainUserpic = UserpicFrame(state->profile.data());
			const auto view = state->profile->forkStoryAcceptanceSnapshot();
			control("stories_normal_avatar_positive", HasUserpicDetails(state->plainUserpic)
				&& view.userpicButton->isVisible() && !view.hasOutline);
			ApplyUnreadStory(state->peer);
			ApplyUnreadStory(state->owner->user());
			state->changedAt = crl::now();
		},
	});
	runner->add({
		.name = u"fork stories: real unread source and dialogs controls"_q,
		.skipReason = skipReason,
		.until = [=] { return Settled(state); },
		.then = [=] {
			const auto source = state->owner->data().stories().source(state->peer->id);
			const auto &strip = state->owner->data().stories().sources(Data::StorySourcesList::NotHidden);
			state->fixture = source && source->ids.size() == 1 && source->unreadCount() == 1
				&& state->peer->hasActiveStories() && state->peer->hasUnreadStories()
				&& ranges::any_of(strip, [=](const Data::StoriesSourceInfo &item) {
					return item.id == state->peer->id && item.unreadCount == 1;
				});
			record("stories_fixture_data", state->fixture);
			const auto window = WindowWidget();
			const auto dialogs = window ? FindAll<Dialogs::Widget>(window) : std::vector<Dialogs::Widget*>();
			state->dialogs = !dialogs.empty() && FindAll<Dialogs::Stories::List>(window).empty();
			for (const auto widget : dialogs) {
				const auto actual = widget->forkStoryAcceptanceSnapshot();
				state->dialogs &= !actual.storiesListPresent && actual.addStoryButton
					&& !actual.addStoryButton->isVisible();
			}
			record("stories_dialogs_hidden", state->dialogs);
			PrepareMenu(state->dialogsMenu);
			Window::FillDialogsEntryMenu(Controller(state->owner), {
				.key = state->owner->data().history(state->peer),
				.section = Dialogs::EntryState::Section::ContextMenu,
			}, AddAction(state->dialogsMenu));
			state->context = NoStoryActions(state->dialogsMenu);
			record("stories_context_hidden", state->context);
		},
	});
	runner->add({
		.name = u"fork stories: actual profile ring menu and normal click"_q,
		.skipReason = skipReason,
		.until = [=] { return state->peer && FindProfile(state->peer) && Settled(state); },
		.then = [=] {
			state->profile = FindProfile(state->peer);
			const auto before = state->profile->forkStoryAcceptanceSnapshot();
			state->storyUserpic = UserpicFrame(state->profile.data());
			state->noRing = !before.hasOutline && !before.liveOutline && !before.outlineSegments
				&& HasUserpicDetails(state->storyUserpic) && state->plainUserpic == state->storyUserpic;
			record("stories_userpic_ring", state->noRing);
			PrepareMenu(state->profileMenu);
			state->profile->forkStoryAcceptanceFillMenu(Controller(state->owner), AddAction(state->profileMenu));
			state->profileHidden = NoStoryActions(state->profileMenu)
				&& FindAll<Dialogs::Stories::List>(state->profile.data()).empty();
			record("stories_profile_hidden", state->profileHidden);
			Click(before.userpicButton);
			const auto alive = state->profile.data();
			const auto after = alive ? alive->forkStoryAcceptanceSnapshot()
				: ProfileTopBar::ForkStoryAcceptanceSnapshot();
			state->normalUserpic = alive && after.photoRequests == before.photoRequests + 1
				&& after.storyRequests == before.storyRequests;
			record("stories_normal_userpic", state->normalUserpic);
			Core::App().hideMediaView();
			// A flag-only peer would make the actual controller reject the normal
			// story as "live finished". Register a real Story/GroupCall instead.
			state->liveSource = ApplyLiveStory(state->peer);
			state->changedAt = crl::now();
		},
	});
	runner->add({
		.name = u"fork stories: live stream outline and real click remain available"_q,
		.skipReason = skipReason,
		.until = [=] { return state->peer && FindProfile(state->peer) && Settled(state); },
		.then = [=] {
			state->profile = FindProfile(state->peer);
			const auto before = state->profile->forkStoryAcceptanceSnapshot();
			const auto frame = UserpicFrame(state->profile.data());
			const auto painted = before.hasOutline && before.liveOutline && before.outlineSegments > 0
				&& HasUserpicDetails(frame) && OutlineBandChanged(state->storyUserpic, frame);
			control("stories_live_ring_positive", painted);
			Click(before.userpicButton);
			const auto alive = state->profile.data();
			const auto after = alive ? alive->forkStoryAcceptanceSnapshot()
				: ProfileTopBar::ForkStoryAcceptanceSnapshot();
			state->live = state->liveSource && painted && alive
				&& after.storyRequests == before.storyRequests + 1
				&& after.lastStoryLiveOnly && after.photoRequests == before.photoRequests;
			state->changedAt = crl::now();
		},
	});
	runner->add({
		.name = u"fork stories: actual live viewer opens and closes"_q,
		.skipReason = skipReason,
		// openPeerStory queues the real live viewer to avoid timer-handler
		// audio starvation. Observe it after that event-loop turn, not intent.
		.until = [=] { return Settled(state); },
		.then = [=] {
			const auto actuallyShown = Core::App().hideMediaView();
			state->live &= actuallyShown;
			record("stories_live_stream_route", state->live);
			control("actual_stories_widget", state->live);
			ApplyUnreadStory(state->peer);
			if (const auto controller = Controller(state->owner)) {
				controller->showPeerInfo(state->owner->user());
			}
			state->changedAt = crl::now();
		},
	});
	runner->add({
		.name = u"fork stories: real self profile has no add story action"_q,
		.skipReason = skipReason,
		.until = [=] {
			if (!state->owner || !Settled(state)) return false;
			const auto self = FindProfile(state->owner->user());
			return self && FindMessageAction(self);
		},
		.then = [=] {
			const auto self = FindProfile(state->owner->user());
			const auto message = FindMessageAction(self);
			const auto buttons = FindAll<Info::Profile::TopBarActionButton>(self);
			auto ordinaryMessages = 0;
			auto addStory = false;
			for (const auto button : buttons) {
				if (!button->isVisible()) continue;
				ordinaryMessages += button->accessibleName() == tr::lng_profile_action_short_message(tr::now);
				addStory |= button->accessibleName() == tr::lng_story_add_button(tr::now);
			}
			PrepareMenu(state->selfMenu);
			self->forkStoryAcceptanceFillMenu(Controller(state->owner), AddAction(state->selfMenu));
			const auto view = self->forkStoryAcceptanceSnapshot();
			// With Stories disabled, the real MainMenu opens ordinary Profile,
			// whose normal action is Message. Set Photo belongs to Source::Stories
			// and is not an ordinary-Profile control. Keep the actual absence and
			// menu checks, then prove the ordinary action with genuine Qt input.
			// Info::WrapWidget already reports its peer's history as activeChat()
			// while showing Profile. A controller key alone cannot prove Message
			// navigated anywhere. Require the actual self-history surface to be
			// absent before the click and visibly present after the transition.
			state->selfHistoryAbsentBeforeClick = !FindVisibleHistoryBar(state->owner->user());
			state->selfProfile = message && ordinaryMessages == 1 && view.profileSource
				&& view.peer == state->owner->user() && view.userpicButton
				&& view.userpicButton->isVisible() && !addStory && !view.hasOutline
				&& NoStoryActions(state->selfMenu, false) && state->selfHistoryAbsentBeforeClick;
			if (message) Click(message);
			// The click may replace/delete this profile: retain no widget across
			// the event-loop turn, observe the actual visible history afterwards.
			state->changedAt = crl::now();
		},
	});
	runner->add({
		.name = u"fork stories: self profile ordinary message action opens saved messages"_q,
		.skipReason = skipReason,
		.until = [=] {
			const auto controller = Controller(state->owner);
			return controller && Settled(state)
				&& controller->activeChatCurrent().peer() == state->owner->user()
				&& FindVisibleHistoryBar(state->owner->user());
		},
		.then = [=] {
			const auto controller = Controller(state->owner);
			const auto key = controller ? controller->activeChatCurrent() : Dialogs::Key();
			const auto history = key.history();
			const auto visibleHistory = FindVisibleHistoryBar(state->owner->user());
			state->selfProfile &= state->selfHistoryAbsentBeforeClick && controller && history
				&& key.peer() == state->owner->user() && history->peer == state->owner->user()
				&& visibleHistory && visibleHistory->forkAcceptancePeer() == history->peer;
			record("stories_self_profile_hidden", state->selfProfile);
			record("stories_hidden", state->fixture && state->dialogs && state->context
				&& state->profileHidden && state->noRing && state->normalUserpic
				&& state->selfProfile && state->live);
			state->peer->setIsContact(state->wasContact);
			// Later avatar/strict-mute cases keep ordinary unread story data,
			// never the live-stream positive-control flag or an open media view.
			ApplyUnreadStory(state->peer);
			Core::App().hideMediaView();
			if (const auto controller = Controller(state->owner)) {
				controller->showPeerHistory(state->peer);
			}
			state->profile = nullptr;
		},
	});
}

} // namespace Test
