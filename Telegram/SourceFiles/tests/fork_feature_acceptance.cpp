// Test-only, offline fixtures over the real Account/Data/Storage/Qt code.
// Compiled only with TDESKTOP_FORK_FEATURE_ACCEPTANCE and test API credentials.
#include "tests/fork_feature_acceptance.h"
#include "tests/fork_story_acceptance.h"
#include "test/test_agent.h"
#include "test/test_box_button.h"
#include "test/test_log.h"
#include "test/test_runner.h"
#include "test/test_widgets.h"
#include "core/application.h"
#include "base/unixtime.h"
#include "base/unique_qptr.h"
#include "calls/calls_call.h"
#include "calls/calls_instance.h"
#include "main/main_account.h"
#include "main/main_domain.h"
#include "main/main_session.h"
#include "main/main_session_settings.h"
#include "main/main_strict_mute.h"
#include "mtproto/mtproto_dc_options.h"
#include "storage/storage_account.h"
#include "data/data_session.h"
#include "data/data_user.h"
#include "data/data_chat.h"
#include "data/data_thread.h"
#include "data/data_changes.h"
#include "data/notify/data_notify_settings.h"
#include "dialogs/dialogs_widget.h"
#include "dialogs/dialogs_main_list.h"
#include "dialogs/ui/dialogs_stories_list.h"
#include "history/history.h"
#include "history/history_item.h"
#include "history/history_unread_things.h"
#include "window/window_controller.h"
#include "window/window_session_controller.h"
#include "window/window_peer_menu.h"
#include "window/notifications_manager.h"
#include "ui/controls/userpic_button.h"
#include "ui/effects/animation_value.h"
#include "ui/effects/animations.h"
#include "ui/dynamic_thumbnails.h"
#include "ui/layers/generic_box.h"
#include "ui/widgets/popup_menu.h"
#include "ui/widgets/menu/menu_add_action_callback_factory.h"
#include "ui/widgets/menu/menu_item_base.h"
#include "styles/style_dialogs.h"
#include "styles/style_widgets.h"
#include "styles/style_userpic_button.h"
#include "lang/lang_keys.h"
#include "mainwindow.h"
#include "settings.h"
#include <QtCore/QDir>
#include <QtCore/QFile>
#include <QtCore/QFileInfo>
#include <QtCore/QEventLoop>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QSaveFile>
#include <QtCore/QTimer>
#include <QtGui/QAction>
#include <QtGui/QPainter>
#include <QtWidgets/QApplication>
#include <QtNetwork/QHostAddress>
#include <QtNetwork/QTcpSocket>

namespace Window {
void PeerMenuAddStrictMuteAction(
    not_null<SessionController*> controller,
    not_null<PeerData*> peer,
    const PeerMenuCallback &addAction);
} // namespace Window

namespace Test {
namespace {
constexpr auto kSelfA = uint64(910001);
constexpr auto kSelfB = uint64(910002);
constexpr auto kOther = uint64(920001);
constexpr auto kPreference = "fork.feature-acceptance.role.v1";

struct State {
    QString phase;
    QString output;
    QJsonObject cases;
    QJsonObject controls;
    Main::Account *a = nullptr;
    Main::Account *b = nullptr;
    UserData *peerA = nullptr;
    UserData *peerB = nullptr;
    History *history = nullptr;
    HistoryItem *message = nullptr;
    QPointer<Ui::Menu::ItemBase> action;
    base::unique_qptr<Ui::PopupMenu> menu;
    Ui::PeerUserpicView photoView;
    std::shared_ptr<QImage> lateView;
    std::unique_ptr<Ui::UserpicButton> avatar;
    std::unique_ptr<Ui::UserpicButton> profileAvatar;
    std::unique_ptr<QTimer> avatarClock;
    crl::time avatarChangedAt = 0;
    bool avatarReady = false;
    bool providerPersonal = false;
    bool providerRemovedImmediately = false;
    bool widgetPersonal = false;
    bool profilePersonal = false;
    bool widgetRemoved = false;
    bool profileRemoved = false;
    std::unique_ptr<QWidget> canvas;
    uint64 anchor = 0;
    crl::time flushStarted = 0;
    bool ready = false;
};

void Record(const std::shared_ptr<State> &s, const char *name, bool value) {
    s->cases.insert(QString::fromLatin1(name), value);
    Check(value, QString::fromLatin1(name));
}
void Control(const std::shared_ptr<State> &s, const char *name, bool value) {
    s->controls.insert(QString::fromLatin1(name), value);
    Check(value, u"negative-control: "_q + QString::fromLatin1(name));
}

MTPUser Self(uint64 id, bool self = true) {
    return MTP_user(MTP_flags((self ? MTPDuser::Flag::f_self : MTPDuser::Flag()) | MTPDuser::Flag::f_first_name),
        MTP_long(id), MTPlong(), MTP_string("Offline Fixture"), MTPstring(), MTPstring(),
        MTPstring(), MTPUserProfilePhoto(), MTPUserStatus(), MTPint(),
        MTPVector<MTPRestrictionReason>(), MTPstring(), MTPstring(), MTPEmojiStatus(),
        MTPVector<MTPUsername>(), MTPRecentStory(), MTPPeerColor(), MTPPeerColor(),
        MTPint(), MTPlong(), MTPlong(), MTPlong());
}

void Photo(not_null<UserData*> peer, bool personal, int id = 71) {
    peer->setPhoto(MTP_userProfilePhoto(
        MTP_flags(personal ? MTPDuserProfilePhoto::Flag::f_personal : MTPDuserProfilePhoto::Flag()),
        MTP_long(id), MTPbytes(), MTP_int(2)));
}

QImage Paint(not_null<PeerData*> peer, Ui::PeerUserpicView &view) {
    auto image = QImage(64, 64, QImage::Format_ARGB32_Premultiplied);
    image.fill(Qt::transparent);
    auto painter = QPainter(&image);
    peer->paintUserpic(painter, view, 0, 0, 64, true);
    painter.end();
    return image;
}

bool ContainsMarker(const QImage &image) {
    for (auto y = 0; y != image.height(); ++y) {
        for (auto x = 0; x != image.width(); ++x) {
            if (image.pixelColor(x, y) == QColor(251, 3, 197)) return true;
        }
    }
    return false;
}

bool FillMarker(not_null<PeerData*> peer) {
    auto view = peer->createUserpicView();
    if (!view.cloud) return false;
    *view.cloud = QImage(64, 64, QImage::Format_ARGB32_Premultiplied);
    view.cloud->fill(QColor(251, 3, 197));
    return ContainsMarker(Paint(peer, view));
}

void InjectIncoming(not_null<Main::Session*> session, uint64 caller, uint64 id) {
    Core::App().calls().handleUpdate(session, MTP_updatePhoneCall(MTP_phoneCallRequested(
        MTP_flags(0), MTP_long(id), MTP_long(1), MTP_int(base::unixtime::now()),
        MTP_long(caller), MTP_long(session->userId().bare), MTP_bytes(QByteArray(32, '\0')),
        MTP_phoneCallProtocol(MTP_flags(0), MTP_int(65), MTP_int(100),
            MTP_vector<MTPstring>({MTP_string("offline-fixture")})))));
}

Main::Account *Account(const QString &role, uint64 self, bool &found) {
    auto &domain = Core::App().domain();
    Main::Account *result = nullptr;
    for (const auto &[index, candidate] : domain.accounts()) {
        if (candidate->mtp().environment() == MTP::Environment::Test
            && candidate->local().readPref<QString>(kPreference) == role) {
            result = candidate.get();
            break;
        }
    }
    found = (result != nullptr);
    if (!result) {
        result = domain.add(MTP::Environment::Test);
        result->local().writePref<QString>(kPreference, role);
    }
    if (!result->sessionExists()) result->createSession(Self(self));
    if (result->session().userId() != UserId(self)) return nullptr;
    return result;
}

QString Unavailable(const std::shared_ptr<State> &s) {
    return s->ready ? QString() : u"offline synthetic account fixture unavailable"_q;
}

void Finish(const std::shared_ptr<State> &s) {
    const auto required = {"fixture_isolated", "network_denied", "stories_hidden", "strict_mute_menu",
        "strict_mute_attention", "strict_mute_mentions", "strict_mute_notifications", "personal_avatars",
        "avatar_late_completion", "avatar_exemptions", "profile_avatar_pixels", "strict_mute_calls", "account_isolation",
        "stories_fixture_data", "stories_dialogs_hidden", "stories_context_hidden", "stories_profile_hidden",
        "stories_userpic_ring", "stories_self_profile_hidden", "stories_normal_userpic", "stories_live_stream_route"};
    auto passed = true;
    for (const auto name : required) {
        passed &= s->cases.value(QString::fromLatin1(name)).toBool(false);
    }
    if (s->phase == u"restart"_q) passed &= s->cases.value(u"account_restart_persistence"_q).toBool(false);
    for (const auto name : {"unmuted_attention", "personal_photo_pixels", "actual_stories_widget",
                            "incoming_call_rings", "stories_live_ring_positive", "stories_normal_avatar_positive"}) {
        passed &= s->controls.value(QString::fromLatin1(name)).toBool(false);
    }
    passed &= (FailureCount() == 0) && (SkippedCount() == 0);
    if (s->phase == u"negative-control"_q) {
        // The driver MUST observe this actual failed check and reject it.
        Record(s, "forced_failure_tripwire", false);
        passed = false;
    }
    auto output = QSaveFile(s->output);
    if (!output.open(QIODevice::WriteOnly)) { Fail(u"native receipt open"_q); return; }
    const auto document = QJsonDocument(QJsonObject{
        {u"schema"_q, 1}, {u"contract"_q, u"fork-feature-acceptance-native-v1"_q},
        {u"phase"_q, s->phase}, {u"status"_q, passed ? u"passed"_q : u"failed"_q},
        {u"source_commit"_q, QString::fromLatin1(TDESKTOP_FORK_ACCEPTANCE_SOURCE_SHA)},
        {u"build_marker"_q, u"TDESKTOP_FORK_FEATURE_ACCEPTANCE_ONLY"_q},
        {u"cases"_q, s->cases}, {u"negative_controls"_q, s->controls},
    }).toJson(QJsonDocument::Compact);
    if (output.write(document) != document.size() || !output.commit()) Fail(u"native receipt commit"_q);
}
} // namespace

void SetupForkFeatureAcceptance(not_null<Runner*> runner) {
    const auto s = std::make_shared<State>();
    s->phase = qEnvironmentVariable("TDESKTOP_FORK_ACCEPTANCE_PHASE");
    s->output = QDir(EvidenceDir()).filePath(u"fork-feature-acceptance-native.json"_q);
    runner->onFinish([=] {
        Finish(s);
        // Release Qt children before either their parents or application/domain
        // teardown; the static Runner retains its callbacks until process exit.
        s->avatarClock.reset();
        s->profileAvatar.reset();
        s->avatar.reset();
        s->menu.reset();
        s->canvas.reset();
    });
    runner->add({
        .name = u"fork acceptance: isolated synthetic accounts"_q,
        .run = [=] {
            auto safe = Active() && qEnvironmentVariable("GITHUB_ACTIONS") == u"true"_q
                && qEnvironmentVariable("RUNNER_ENVIRONMENT") == u"github-hosted"_q
                && qEnvironmentVariable("TDESKTOP_FORK_ACCEPTANCE_NETWORK_BLOCKED") == u"1"_q
                && (s->phase == u"seed"_q || s->phase == u"restart"_q || s->phase == u"negative-control"_q);
            const auto root = qEnvironmentVariable("TDESKTOP_FORK_ACCEPTANCE_ROOT");
            auto marker = QFile(QDir(root).filePath(u"fork-acceptance.marker"_q));
            const auto nonce = qEnvironmentVariable("TDESKTOP_FORK_ACCEPTANCE_NONCE").toUtf8();
            safe &= !root.isEmpty() && QDir::isAbsolutePath(root) && nonce.size() == 64
                && QFileInfo(QCoreApplication::applicationFilePath()).absoluteFilePath().startsWith(
                    QDir(root).absolutePath() + '/');
            safe &= marker.open(QIODevice::ReadOnly) && marker.size() == 64 && marker.readAll() == nonce;
            if (s->phase != u"restart"_q) {
                for (const auto &[index, account] : Core::App().domain().accounts()) safe &= !account->sessionExists();
            }
            Record(s, "fixture_isolated", safe);
            if (!safe) return;
            // The trusted driver first connects successfully to this exact public
            // IPv4/port from its own process, then installs/readbacks a firewall
            // rule for THIS executable. No synthetic data exists before this
            // real denied transport control finishes.
            const auto address = QHostAddress(qEnvironmentVariable("TDESKTOP_FORK_ACCEPTANCE_PROBE_ADDRESS"));
            const auto validAddress = address.protocol() == QAbstractSocket::IPv4Protocol
                && !address.isLoopback() && !address.isNull();
            auto probe = QTcpSocket();
            if (validAddress) probe.connectToHost(address, 443);
            const auto denied = validAddress && !probe.waitForConnected(3000);
            probe.abort();
            Record(s, "network_denied", denied);
            if (!denied) return;
            auto foundA = false, foundB = false;
            s->a = Account(u"A"_q, kSelfA, foundA);
            if (!s->a) return;
            Core::App().domain().activate(s->a);
            s->b = Account(u"B"_q, kSelfB, foundB);
            if (!s->b) return;
            s->peerA = s->a->session().data().processUser(Self(kOther, false));
            s->peerB = s->b->session().data().processUser(Self(kOther, false));
            for (const auto peer : {s->peerA, s->peerB}) peer->setName(u"Synthetic Peer"_q, {}, {}, {});
            s->history = s->a->session().data().history(s->peerA);
            s->history->clearFolder();
            s->a->session().data().chatsList()->setLoaded();
            s->message = s->history->addNewLocalMessage({.id = s->history->owner().nextLocalMessageId(),
                .flags = MessageFlag::Local | MessageFlag::HasFromId | MessageFlag::ClientSideUnread
                    | MessageFlag::MentionsMe | MessageFlag::MediaIsUnread,
                .from = s->peerA->id, .date = 1700000000}, {u"Synthetic message"_q}, MTP_messageMediaEmpty());
            s->history->updateChatListExistence();
            s->history->setChatListTimeId(1700000000);
            if (s->phase == u"restart"_q) {
                Record(s, "account_restart_persistence", foundA && foundB
                    && Main::IsStrictMuted(s->peerA) && !Main::IsStrictMuted(s->peerB));
            }
            s->a->session().strictMute().set(s->peerA, false);
            s->b->session().strictMute().set(s->peerB, false);
            Core::App().domain().activate(s->a);
            s->canvas = std::make_unique<QWidget>();
            s->canvas->resize(512, 512);
            s->ready = true;
        },
    });
    AppendForkStoryAcceptance(runner,
        [=]() -> Main::Session* { return s->a ? &s->a->session() : nullptr; },
        [=]() -> UserData* { return s->peerA; },
        [=] { return Unavailable(s); },
        [=](const char *name, bool value) { Record(s, name, value); },
        [=](const char *name, bool value) { Control(s, name, value); });
    runner->add({
        .name = u"fork acceptance: trigger real strict-mute menu action"_q,
        .skipReason = [=] { return Unavailable(s); },
        .run = [=] {
            const auto controller = Core::App().activePrimaryWindow()->sessionController();
            s->menu = base::make_unique_q<Ui::PopupMenu>(Core::App().activePrimaryWindow()->widget());
            const auto add = Ui::Menu::CreateAddActionCallback(s->menu.get());
            Window::PeerMenuAddStrictMuteAction(controller, s->peerA,
                Ui::Menu::MenuCallback([&](Ui::Menu::MenuCallback::Args &&args) {
                    const auto item = add(std::move(args));
                    s->action = item;
                    return item;
                }));
            if (s->action) s->action->trigger();
        },
        .until = [=] {
            const auto box = FindFirst<Ui::GenericBox>(Core::App().activePrimaryWindow()->widget());
            return BoxButtonReady(box, tr::lng_strict_mute_enable(tr::now));
        },
        .then = [=] {
            const auto box = FindFirst<Ui::GenericBox>(Core::App().activePrimaryWindow()->widget());
            const auto clicked = ClickBoxButton(box, tr::lng_strict_mute_enable(tr::now));
            Record(s, "strict_mute_menu", clicked && Main::IsStrictMuted(s->peerA));
        },
    });
    runner->add({
        .name = u"fork acceptance: real unread projection and notification scheduler"_q,
        .skipReason = [=] { return Unavailable(s); },
        .then = [=] {
            s->anchor = s->history->sortKeyInChatList(FilterId());
            s->history->setUnreadCount(7);
            s->history->unreadMentions().setCount(3);
            s->history->unreadReactions().setCount(2);
            s->history->unreadPollVotes().setCount(1);
            const auto raw = s->history->chatListUnreadState().messages;
            const auto muted = s->a->session().data().unreadBadge();
            const auto mutedBadges = s->history->chatListBadgesState();
            s->history->setChatListTimeId(1700001000);
            const auto frozen = s->history->sortKeyInChatList(FilterId()) == s->anchor;
            s->a->session().strictMute().set(s->peerA, false);
            const auto unmuted = s->a->session().data().unreadBadge();
            const auto unmutedBadges = s->history->chatListBadgesState();
            Control(s, "unmuted_attention", unmuted > muted);
            s->a->session().strictMute().set(s->peerA, true);
            Record(s, "strict_mute_mentions", s->message->isUnreadMention() && mutedBadges.empty()
                && unmutedBadges.mention && unmutedBadges.reaction && unmutedBadges.poll
                && s->history->unreadMentions().count() == 3 && s->history->unreadReactions().count() == 2
                && s->history->unreadPollVotes().count() == 1 && s->history->chatListBadgesState().empty());
            Record(s, "strict_mute_attention", raw == 7 && frozen && s->history->chatListUnreadState().messages == raw
                && s->a->session().data().unreadBadge() == muted);
            auto &system = Core::App().notifications();
            system.clearAllFast();
            for (const auto type : {Data::ItemNotificationType::Message, Data::ItemNotificationType::Reaction,
                                    Data::ItemNotificationType::PollVote}) {
                const auto notification = Data::ItemNotification{
                    .item = s->message, .reactionOrVoteSender = s->peerA, .type = type};
                s->history->pushNotification(notification);
                system.schedule(notification);
            }
            const auto blocked = system.forkAcceptancePendingCount() == 0;
            s->a->session().strictMute().set(s->peerA, false);
            s->history->pushNotification({.item = s->message});
            system.schedule({.item = s->message});
            const auto allowed = system.forkAcceptancePendingCount() > 0;
            system.clearAllFast();
            s->a->session().strictMute().set(s->peerA, true);
            Record(s, "strict_mute_notifications", blocked && allowed);
        },
    });
    runner->add({
        .name = u"fork acceptance: actual personal-photo provider and widgets"_q,
        .skipReason = [=] { return Unavailable(s); },
        .then = [=] {
            Photo(s->peerA, true);
            s->photoView = s->peerA->createUserpicView();
            if (!s->photoView.cloud) { Record(s, "personal_avatars", false); return; }
            *s->photoView.cloud = QImage(64, 64, QImage::Format_ARGB32_Premultiplied);
            s->photoView.cloud->fill(QColor(251, 3, 197));
            s->providerPersonal = ContainsMarker(Paint(s->peerA, s->photoView));
            Control(s, "personal_photo_pixels", s->providerPersonal);
            s->avatar = std::make_unique<Ui::UserpicButton>(s->canvas.get(), s->peerA, st::defaultUserpicButton);
            s->avatar->show();
            s->widgetPersonal = ContainsMarker(s->avatar->grab().toImage());
            const auto controller = Core::App().activePrimaryWindow()->sessionController();
            s->profileAvatar = std::make_unique<Ui::UserpicButton>(s->canvas.get(), controller, s->peerA,
                Ui::UserpicButton::Role::OpenPhoto, Ui::UserpicButton::Source::PeerPhoto, st::defaultUserpicButton);
            s->profileAvatar->show();
            s->profilePersonal = ContainsMarker(s->profileAvatar->grab().toImage());
            // Hidden widgets do not necessarily receive compositor frames. Use
            // the existing harness clock protocol to tick the REAL animation
            // manager on the event loop; do not disable animation or fake values.
            s->avatarClock = std::make_unique<QTimer>();
            QObject::connect(s->avatarClock.get(), &QTimer::timeout, s->canvas.get(), [] {
                SettlePostponedCalls();
                Core::App().animationManager().update();
            });
            s->avatarClock->start(16);
            s->lateView = s->photoView.cloud;
            Photo(s->peerA, false);
            // The real provider must revoke pixels immediately. The widget has
            // its normal 500ms appearance animation; inspect its settled frame
            // in the next stage rather than disabling or racing that animation.
            s->providerRemovedImmediately = !ContainsMarker(Paint(s->peerA, s->photoView));
            s->avatarChangedAt = crl::now();
            s->avatarReady = true;
        },
    });
    runner->add({
        .name = u"fork acceptance: settled remote-photo hiding and obsolete completion"_q,
        .skipReason = [=] { return !s->avatarReady ? u"avatar fixture unavailable"_q : Unavailable(s); },
        .until = [=] {
            return crl::now() - s->avatarChangedAt >= 100
                && !s->avatar->forkAcceptanceAnimating() && !s->profileAvatar->forkAcceptanceAnimating();
        },
        .then = [=] {
            s->widgetRemoved = !ContainsMarker(s->avatar->grab().toImage());
            s->profileRemoved = !ContainsMarker(s->profileAvatar->grab().toImage());
            s->lateView->fill(QColor(251, 3, 197));
            Record(s, "avatar_late_completion", s->providerRemovedImmediately
                && !ContainsMarker(Paint(s->peerA, s->photoView))
                && !ContainsMarker(s->avatar->grab().toImage())
                && !ContainsMarker(s->profileAvatar->grab().toImage()));
            Photo(s->peerA, true);
            s->avatarChangedAt = crl::now();
        },
    });
    runner->add({
        .name = u"fork acceptance: settled personal-photo restoration and account cache isolation"_q,
        .skipReason = [=] { return !s->avatarReady ? u"avatar fixture unavailable"_q : Unavailable(s); },
        .until = [=] {
            return crl::now() - s->avatarChangedAt >= 100
                && !s->avatar->forkAcceptanceAnimating() && !s->profileAvatar->forkAcceptanceAnimating();
        },
        .then = [=] {
            s->avatarClock->stop();
            const auto restored = ContainsMarker(Paint(s->peerA, s->photoView));
            const auto restoredWidget = ContainsMarker(s->avatar->grab().toImage());
            const auto restoredProfile = ContainsMarker(s->profileAvatar->grab().toImage());
            Record(s, "personal_avatars", s->providerPersonal && s->widgetPersonal
                && s->providerRemovedImmediately && s->widgetRemoved && restored && restoredWidget);
            Record(s, "profile_avatar_pixels", s->profilePersonal && s->profileRemoved && restoredProfile);
            Photo(s->peerB, false);
            auto other = s->peerB->createUserpicView();
            other.cloud = s->photoView.cloud;
            other.cached = Paint(s->peerA, s->photoView);
            const auto poisoned = ContainsMarker(other.cached);
            const auto accountPixels = poisoned && !ContainsMarker(Paint(s->peerB, other));
            Record(s, "account_isolation", s->peerA->id == s->peerB->id && s->peerA != s->peerB
                && Main::IsStrictMuted(s->peerA) && !Main::IsStrictMuted(s->peerB)
                && accountPixels && ContainsMarker(Paint(s->peerA, s->photoView)));
            Core::App().domain().activate(s->b);
            Core::App().domain().activate(s->a);
        },
    });
    runner->add({
        .name = u"fork acceptance: real exempt avatar providers"_q,
        .skipReason = [=] { return Unavailable(s); },
        .then = [=] {
            auto &data = s->a->session().data();
            const auto self = s->a->session().user();
            const auto bot = data.processUser(Self(kOther + 1, false));
            bot->setBotInfoVersion(1);
            const auto service = data.processUser(Self(777000, false));
            const auto group = data.chat(ChatId(kOther + 2));
            group->setName(u"Synthetic Group"_q);
            Photo(self, false, 81);
            Photo(bot, false, 82);
            Photo(service, false, 83);
            group->setPhoto(MTP_chatPhoto(MTP_flags(0), MTP_long(84), MTPbytes(), MTP_int(2)));
            Record(s, "avatar_exemptions", self->isSelf() && bot->isBot() && service->isServiceUser()
                && FillMarker(self) && FillMarker(bot) && FillMarker(service) && FillMarker(group));
        },
    });
    runner->add({
        .name = u"fork acceptance: real incoming-call instance and panel"_q,
        .skipReason = [=] { return Unavailable(s); },
        .then = [=] {
            auto &session = s->a->session();
            auto &calls = Core::App().calls();
            session.strictMute().set(s->peerA, true);
            const auto soundBefore = calls.forkAcceptanceSoundEvents();
            InjectIncoming(&session, kOther, 810001);
            auto call = calls.currentCall();
            const auto initiallySilent = call && call->incomingNotificationsSuppressed()
                && !call->forkAcceptanceWaitingTrack() && !calls.hasVisiblePanel(&session);
            if (call) {
                call->forkAcceptanceInjectState(Calls::Call::ExchangingKeys);
                call->forkAcceptanceInjectState(Calls::Call::Busy);
                call->forkAcceptanceInjectState(Calls::Call::Ended);
            }
            const auto noMutedSound = calls.forkAcceptanceSoundEvents() == soundBefore;
            session.strictMute().set(s->peerA, false);
            InjectIncoming(&session, kOther, 810002);
            call = calls.currentCall();
            const auto normal = call && !call->incomingNotificationsSuppressed()
                && call->forkAcceptanceWaitingTrack() && calls.hasVisiblePanel(&session);
            Control(s, "incoming_call_rings", normal);
            session.strictMute().set(s->peerA, true);
            const auto stopped = call && call->incomingNotificationsSuppressed()
                && !call->forkAcceptanceWaitingTrack() && !calls.hasVisiblePanel(&session);
            session.strictMute().set(s->peerA, false);
            const auto latched = call && call->incomingNotificationsSuppressed()
                && !call->forkAcceptanceWaitingTrack() && !calls.hasVisiblePanel(&session);
            if (call) call->forkAcceptanceInjectState(Calls::Call::Ended);
            InjectIncoming(&session, kOther, 810003);
            call = calls.currentCall();
            if (call) call->forkAcceptanceInjectState(Calls::Call::Established);
            session.strictMute().set(s->peerA, true);
            const auto established = call && !call->incomingNotificationsSuppressed()
                && call->state() == Calls::Call::Established && calls.hasVisiblePanel(&session);
            if (call) call->forkAcceptanceInjectState(Calls::Call::Ended);
            calls.forkAcceptanceCreateOutgoing(s->peerA);
            call = calls.currentCall();
            const auto outgoingBefore = calls.forkAcceptanceSoundEvents();
            const auto outgoing = call && call->type() == Calls::Call::Type::Outgoing
                && !call->incomingNotificationsSuppressed() && calls.hasVisiblePanel(&session);
            if (call) {
                call->forkAcceptanceInjectState(Calls::Call::ExchangingKeys);
                call->forkAcceptanceInjectState(Calls::Call::Ended);
            }
            Record(s, "strict_mute_calls", initiallySilent && noMutedSound && normal && stopped && latched
                && established && outgoing && calls.forkAcceptanceSoundEvents() > outgoingBefore);
        },
    });
    // Let normal Storage::Account timers flush before the runner's ordinary quit;
    // the driver relaunches the same disposable profile for the restart phase.
    runner->add({.name = u"fork acceptance: flush account-local persistence"_q,
        .skipReason = [=] { return Unavailable(s); },
        .run = [=] { s->flushStarted = crl::now(); },
        .until = [=] { return crl::now() - s->flushStarted >= 3000; }});
}
} // namespace Test
