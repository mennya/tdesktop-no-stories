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
#include "storage/storage_domain.h"
#include "storage/cache/storage_cache_database.h"
#include "data/components/recent_peers.h"
#include "data/data_session.h"
#include "data/data_types.h"
#include "data/data_user.h"
#include "data/data_chat.h"
#include "data/data_thread.h"
#include "data/data_changes.h"
#include "data/notify/data_notify_settings.h"
#include "dialogs/dialogs_widget.h"
#include "dialogs/dialogs_key.h"
#include "dialogs/dialogs_main_list.h"
#include "dialogs/ui/dialogs_stories_list.h"
#include "history/history.h"
#include "history/view/history_view_top_bar_widget.h"
#include "info/profile/info_profile_top_bar.h"
#include "ui/empty_userpic.h"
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
#include "styles/style_info.h"
#include "styles/style_info_profile_top_bar.h"
#include "styles/style_window.h"
#include "styles/style_widgets.h"
#include "styles/style_userpic_button.h"
#include "lang/lang_keys.h"
#include "mainwindow.h"
#include "settings.h"
#include <QtCore/QDir>
#include <QtCore/QBuffer>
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
#include <cmath>

namespace Test {
namespace {
constexpr auto kSelfA = uint64(910001);
constexpr auto kSelfB = uint64(910002);
constexpr auto kOther = uint64(920001);
constexpr auto kPreference = "fork.feature-acceptance.role.v1";

enum class AvatarSurface { Chat, Profile, Menu };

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
    int strictMuteActionCount = 0;
    base::unique_qptr<Ui::PopupMenu> menu;
    Ui::PeerUserpicView photoView;
    std::shared_ptr<QImage> lateView;
    Ui::PeerUserpicView accountBView;
    std::unique_ptr<QTimer> avatarClock;
    QPointer<Ui::GenericBox> avatarMenu;
    crl::time avatarChangedAt = 0;
    AvatarSurface avatarSurface = AvatarSurface::Chat;
    UserData *surfacePeer = nullptr;
    bool accountFoundA = false;
    bool accountFoundB = false;
    bool cacheReadA = false;
    bool cacheReadB = false;
    bool cacheOwnA = false;
    bool cacheOwnB = false;
    bool initialAvatarPersistence = false;
    bool surfacePersonal[3] = {};
    bool surfaceInitials[3] = {};
    bool surfaceLate[3] = {};
    bool surfaceRestored[3] = {};
    bool switchA = false;
    bool switchB = false;
    bool mutedCallSilent = false;
    bool mutedCallNoSound = false;
    bool normalCallRings = false;
    bool midRingStopped = false;
    bool midRingLatched = false;
    bool establishedCallExempt = false;
    bool outgoingCallExempt = false;
    int mutedCallSoundBefore = 0;
    int outgoingCallSoundBefore = 0;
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
    const auto ratio = style::DevicePixelRatio();
    auto image = QImage(64 * ratio, 64 * ratio, QImage::Format_ARGB32_Premultiplied);
    image.setDevicePixelRatio(ratio);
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

// A positive oracle bypasses the photo-provider decision under test. Compare
// real surface pixels with the separately constructed known-name initials at
// the declared size; also require actual foreground glyphs and centered bounds.
// A blank, clipped, shifted or merely non-magenta frame cannot satisfy this.
bool Initials(const QImage &image, not_null<PeerData*> peer, int referenceSize = 0) {
    if (image.isNull() || image.width() != image.height() || image.width() < 24) return false;
    const auto size = image.width();
    const auto full = referenceSize ? referenceSize : size;
    auto expected = QImage(full, full, QImage::Format_ARGB32_Premultiplied);
    expected.fill(Qt::transparent);
    auto painter = QPainter(&expected);
    auto empty = Ui::EmptyUserpic(Ui::EmptyUserpic::UserpicColor(peer->colorIndex()), peer->name());
    empty.paintCircle(painter, 0, 0, full, full);
    painter.end();
    if (full != size) expected = expected.scaled(size, size, Qt::IgnoreAspectRatio, Qt::SmoothTransformation);
    const auto colorsClose = [](QColor a, QColor b, int tolerance) {
        return std::abs(a.red() - b.red()) <= tolerance
            && std::abs(a.green() - b.green()) <= tolerance
            && std::abs(a.blue() - b.blue()) <= tolerance
            && std::abs(a.alpha() - b.alpha()) <= tolerance;
    };
    auto compared = 0, matched = 0, glyphs = 0;
    auto bounds = QRect();
    const auto foreground = st::historyPeerUserpicFg->c;
    for (auto y = 0; y != size; ++y) {
        for (auto x = 0; x != size; ++x) {
            const auto dx = x - size / 2., dy = y - size / 2.;
            if (dx * dx + dy * dy > size * size * 0.18) continue;
            const auto actual = image.pixelColor(x, y);
            ++compared;
            if (colorsClose(actual, expected.pixelColor(x, y), 3)) ++matched;
            if (colorsClose(actual, foreground, 3)) {
                ++glyphs;
                bounds = bounds.united(QRect(x, y, 1, 1));
            }
        }
    }
    return compared > 0 && matched * 100 >= compared * 99
        && glyphs > size * size / 100 && glyphs < size * size / 3
        && bounds.width() > size / 5 && bounds.height() > size / 6
        && std::abs(bounds.center().x() - size / 2) <= size / 8
        && std::abs(bounds.center().y() - size / 2) <= size / 8
        && !ContainsMarker(image);
}

QByteArray CachedPhoto(QColor color) {
    auto image = QImage(64, 64, QImage::Format_ARGB32_Premultiplied);
    image.fill(color);
    {
        // A genuine photo has details, also observed by the Story baseline.
        auto painter = QPainter(&image);
        painter.fillRect(QRect(24, 24, 16, 16), QColor(19, 23, 29));
    }
    auto bytes = QByteArray();
    auto buffer = QBuffer(&bytes);
    if (!buffer.open(QIODevice::WriteOnly) || !image.save(&buffer, "PNG")) return {};
    return bytes;
}

void PutCachedPhoto(not_null<UserData*> peer, QColor color) {
    peer->owner().cache().put(peer->userpicLocation().file().cacheKey(),
        Storage::Cache::Database::TaggedValue(CachedPhoto(color), Data::kImageCacheTag));
}

void ReadCachedPhotos(const std::shared_ptr<State> &s) {
    s->cacheReadA = s->cacheReadB = false;
    s->cacheOwnA = s->cacheOwnB = false;
    for (auto account = 0; account != 2; ++account) {
        const auto peer = account ? s->peerB : s->peerA;
        peer->owner().cache().get(peer->userpicLocation().file().cacheKey(),
            [s, account](QByteArray &&bytes) {
                // Database callbacks run on its queue. No Qt/account/State access
                // there: transfer owned bytes to the ordinary main event loop.
                crl::on_main([s, account, bytes = std::move(bytes)] {
                    const auto expected = CachedPhoto(account ? QColor(3, 197, 251) : QColor(251, 3, 197));
                    const auto own = !expected.isEmpty() && bytes == expected;
                    if (account) { s->cacheOwnB = own; s->cacheReadB = true; }
                    else { s->cacheOwnA = own; s->cacheReadA = true; }
                });
            });
    }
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

Main::Account *Account(const QString &role, uint64 self, bool restart, bool &found) {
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
    if (restart && (!result || !result->sessionExists())) return nullptr;
    if (!result) {
        result = domain.add(MTP::Environment::Test);
        result->local().writePref<QString>(kPreference, role);
    }
    if (!result->sessionExists()) {
        result->createSession(Self(self));
        result->local().writeMtpData();
        result->local().writeMtpConfig();
        result->local().writeSelf();
    }
    if (result->session().userId() != UserId(self)) return nullptr;
    return result;
}

QString Unavailable(const std::shared_ptr<State> &s) {
    return s->ready ? QString() : u"offline synthetic account fixture unavailable"_q;
}

struct Surface {
    QWidget *widget = nullptr;
    Ui::UserpicButton *button = nullptr;
    QRect picture;
    bool geometry = false;
};

QRect ButtonPicture(not_null<Ui::UserpicButton*> button, const style::UserpicButton &st) {
    const auto x = (st.photoPosition.x() < 0) ? (button->width() - st.photoSize) / 2 : st.photoPosition.x();
    const auto y = (st.photoPosition.y() < 0) ? (button->height() - st.photoSize) / 2 : st.photoPosition.y();
    return QRect(x, y, st.photoSize, st.photoSize);
}

Surface CurrentSurface(const std::shared_ptr<State> &s) {
    const auto window = Core::App().activePrimaryWindow();
    if (!window || !s->surfacePeer) return {};
    const auto root = window->widget().get();
    if (s->avatarSurface == AvatarSurface::Profile) {
        for (const auto bar : FindAll<Info::Profile::TopBar>(root)) {
            const auto view = bar->forkStoryAcceptanceSnapshot();
            if (!bar->isVisible() || view.peer != s->surfacePeer || !view.profileSource) continue;
            const auto expected = QRect((bar->width() - st::infoProfileTopBarPhotoSize) / 2,
                st::infoProfileTopBarPhotoTop, st::infoProfileTopBarPhotoSize, st::infoProfileTopBarPhotoSize);
            return {bar, nullptr, view.userpicGeometry,
                view.userpicButton && view.userpicButton->isVisible()
                    && view.userpicGeometry == expected && bar->rect().contains(expected)};
        }
    } else if (s->avatarSurface == AvatarSurface::Chat) {
        for (const auto bar : FindAll<HistoryView::TopBarWidget>(root)) {
            if (!bar->isVisible() || bar->forkAcceptancePeer() != s->surfacePeer) continue;
            const auto button = dynamic_cast<Ui::UserpicButton*>(bar->forkAcceptanceUserpic());
            if (!button || button->forkAcceptancePeer() != s->surfacePeer) continue;
            const auto picture = button->forkAcceptancePhotoGeometry();
            return {button, button, picture, button->isVisible()
                && picture == ButtonPicture(button, st::topBarInfoButton)
                && button->rect().contains(picture) && bar->rect().contains(button->geometry())};
        }
    } else {
        for (const auto box : FindAll<Ui::GenericBox>(root)) {
            if (!box->isVisible()) continue;
            for (const auto button : FindAll<Ui::UserpicButton>(box)) {
                if (button->forkAcceptancePeer() != s->surfacePeer) continue;
                const auto picture = button->forkAcceptancePhotoGeometry();
                return {button, button, picture, button->isVisible()
                    && picture == ButtonPicture(button, st::mainMenuUserpic)
                    && button->rect().contains(picture)
                    && box->rect().contains(QRect(button->mapTo(box, QPoint()), button->size()))};
            }
        }
    }
    return {};
}

void OpenAvatarSurface(const std::shared_ptr<State> &s, AvatarSurface surface, not_null<UserData*> peer) {
    if (s->avatarMenu) s->avatarMenu->closeBox();
    s->avatarMenu = nullptr;
    s->avatarSurface = surface;
    s->surfacePeer = peer;
    const auto controller = Core::App().activePrimaryWindow()->sessionController();
    if (surface == AvatarSurface::Profile) controller->showPeerInfo(peer);
    else if (surface == AvatarSurface::Chat) {
        // The real primary chat header shows its avatar in one-column layout.
        // Stay strictly below the normal two-column minimum, rather than
        // checking a hidden control at exactly that breakpoint.
        Core::App().activePrimaryWindow()->widget()->resize(
            st::columnMinimalWidthMain + st::columnMinimalWidthLeft / 2, 760);
        controller->showPeerHistory(peer);
    }
    else {
        // The genuine peer-menu contact confirmation owns this standard avatar.
        // Merely opening and closing it sends no delete/contact request: the
        // confirmed callback is never invoked by this acceptance fixture.
        Window::PeerMenuDeleteContact(controller, peer);
    }
    s->avatarChangedAt = crl::now();
}

bool AvatarSurfaceReady(const std::shared_ptr<State> &s) {
    const auto surface = CurrentSurface(s);
    return surface.widget && crl::now() - s->avatarChangedAt >= 650
        && (!surface.button || !surface.button->forkAcceptanceAnimating());
}

QImage SurfaceFrame(const std::shared_ptr<State> &s) {
    const auto surface = CurrentSurface(s);
    return (surface.widget && surface.geometry && surface.picture.isValid())
        ? surface.widget->grab(surface.picture).toImage().convertToFormat(QImage::Format_ARGB32_Premultiplied)
        : QImage();
}

bool SurfaceInitials(const std::shared_ptr<State> &s, not_null<UserData*> peer) {
    const auto image = SurfaceFrame(s);
    const auto referenceSize = (s->avatarSurface == AvatarSurface::Profile)
        ? int(st::infoProfileTopBarPhotoSize * image.devicePixelRatio()) : 0;
    return Initials(image, peer, referenceSize);
}

bool SurfaceMarker(const std::shared_ptr<State> &s) {
    const auto image = SurfaceFrame(s);
    auto pixels = 0;
    for (auto y = 0; y != image.height(); ++y) {
        for (auto x = 0; x != image.width(); ++x) {
            if (image.pixelColor(x, y) == QColor(251, 3, 197)) ++pixels;
        }
    }
    return !image.isNull() && pixels > image.width() * image.height() / 4;
}

void RememberMenu(const std::shared_ptr<State> &s) {
    if (s->avatarSurface != AvatarSurface::Menu) return;
    const auto surface = CurrentSurface(s);
    auto widget = surface.widget;
    while (widget) {
        if (const auto box = dynamic_cast<Ui::GenericBox*>(widget)) {
            s->avatarMenu = box;
            break;
        }
        widget = widget->parentWidget();
    }
}

void AppendAvatarSurface(not_null<Runner*> runner, const std::shared_ptr<State> &s, AvatarSurface surface) {
    const auto index = int(surface);
    const auto label = (surface == AvatarSurface::Chat) ? u"chat"_q
        : (surface == AvatarSurface::Profile) ? u"profile"_q : u"peer-menu confirmation"_q;
    runner->add({
        .name = u"fork avatars: actual "_q + label + u" personal-photo pixels"_q,
        .skipReason = [=] { return Unavailable(s); },
        .run = [=] {
            Photo(s->peerA, true);
            s->photoView = s->peerA->createUserpicView();
            OpenAvatarSurface(s, surface, s->peerA);
        },
        .until = [=] { return AvatarSurfaceReady(s); },
        .then = [=] {
            RememberMenu(s);
            s->surfacePersonal[index] = ContainsMarker(Paint(s->peerA, s->photoView)) && SurfaceMarker(s);
            Check(s->surfacePersonal[index], label + u" actual personal-photo positive pixels"_q);
            s->lateView = s->photoView.cloud;
            Photo(s->peerA, false);
            Check(Initials(Paint(s->peerA, s->photoView), s->peerA), label + u" provider immediately shows initials"_q);
            s->avatarChangedAt = crl::now();
        },
    });
    runner->add({
        .name = u"fork avatars: actual "_q + label + u" centered initials after removal"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return AvatarSurfaceReady(s); },
        .then = [=] {
            s->surfaceInitials[index] = SurfaceInitials(s, s->peerA);
            Check(s->surfaceInitials[index], label + u" actual initials, nonblank and correct geometry"_q);
            if (s->lateView) s->lateView->fill(QColor(251, 3, 197));
            s->avatarChangedAt = crl::now();
        },
    });
    runner->add({
        .name = u"fork avatars: actual "_q + label + u" obsolete completion stays initials"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return AvatarSurfaceReady(s); },
        .then = [=] {
            s->surfaceLate[index] = s->lateView && Initials(Paint(s->peerA, s->photoView), s->peerA)
                && SurfaceInitials(s, s->peerA);
            Check(s->surfaceLate[index], label + u" stale photo completion cannot replace initials"_q);
            Photo(s->peerA, true);
            s->avatarChangedAt = crl::now();
        },
    });
    runner->add({
        .name = u"fork avatars: actual "_q + label + u" same-ID personal-photo restore"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return AvatarSurfaceReady(s); },
        .then = [=] {
            s->surfaceRestored[index] = ContainsMarker(Paint(s->peerA, s->photoView)) && SurfaceMarker(s);
            Check(s->surfaceRestored[index], label + u" restored personal photo paints in its real surface"_q);
            if (s->avatarMenu) s->avatarMenu->closeBox();
            s->avatarMenu = nullptr;
        },
    });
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
                            "incoming_call_rings", "stories_live_ring_positive", "stories_normal_avatar_positive", "avatar_initials_oracle"}) {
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
        if (s->avatarMenu) s->avatarMenu->closeBox();
        s->avatarMenu = nullptr;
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
            s->a = Account(u"A"_q, kSelfA, s->phase == u"restart"_q, foundA);
            if (!s->a) return;
            Core::App().domain().activate(s->a);
            s->b = Account(u"B"_q, kSelfB, s->phase == u"restart"_q, foundB);
            if (!s->b) return;
            s->accountFoundA = foundA;
            s->accountFoundB = foundB;
            if (s->phase == u"restart"_q) {
                // Restore ordinary encrypted RecentPeers records BEFORE any
                // synthetic TL/name/photo update could overwrite stored flags.
                s->a->local().readSearchSuggestions();
                s->b->local().readSearchSuggestions();
                s->peerA = s->a->session().data().userLoaded(UserId(kOther));
                s->peerB = s->b->session().data().userLoaded(UserId(kOther));
            } else {
                s->peerA = s->a->session().data().processUser(Self(kOther, false));
                s->peerB = s->b->session().data().processUser(Self(kOther, false));
                s->peerA->setName(u"Synthetic Peer"_q, {}, {}, {});
                s->peerB->setName(u"Different Account"_q, {}, {}, {});
                Photo(s->peerA, true);
                Photo(s->peerB, false);
                PutCachedPhoto(s->peerA, QColor(251, 3, 197));
                PutCachedPhoto(s->peerB, QColor(3, 197, 251));
            }
            if (!s->peerA || !s->peerB) {
                Record(s, "account_restart_persistence", false);
                return;
            }
            s->photoView = s->peerA->createUserpicView();
            s->accountBView = s->peerB->createUserpicView();
            s->peerA->loadUserpic();
            ReadCachedPhotos(s);
            s->history = s->a->session().data().history(s->peerA);
            s->history->clearFolder();
            s->a->session().data().chatsList()->setLoaded();
            s->message = s->history->addNewLocalMessage({.id = s->history->owner().nextLocalMessageId(),
                .flags = MessageFlag::Local | MessageFlag::HasFromId | MessageFlag::ClientSideUnread
                    | MessageFlag::MentionsMe | MessageFlag::MediaIsUnread,
                .from = s->peerA->id, .date = 1700000000}, {u"Synthetic message"_q}, MTP_messageMediaEmpty());
            s->history->updateChatListExistence();
            s->history->setChatListTimeId(1700000000);
            Core::App().domain().activate(s->a);
            Core::App().activePrimaryWindow()->widget()->resize(640, 760);
            s->canvas = std::make_unique<QWidget>();
            // Tick the REAL animation manager with the existing harness clock
            // protocol; neither disable animation nor inject settled values.
            s->avatarClock = std::make_unique<QTimer>();
            QObject::connect(s->avatarClock.get(), &QTimer::timeout, s->canvas.get(), [] {
                SettlePostponedCalls();
                Core::App().animationManager().update();
            });
            s->avatarClock->start(16);

        },
    });
    runner->add({
        .name = u"fork acceptance: restore actual account photo policy and disk cache"_q,
        .until = [=] {
            return s->peerA && s->peerB && s->cacheReadA && s->cacheReadB
                && s->photoView.cloud && !s->photoView.cloud->isNull();
        },
        .then = [=] {
            s->initialAvatarPersistence = s->peerA->id == s->peerB->id && s->peerA != s->peerB
                && s->peerA->name() == u"Synthetic Peer"_q
                && s->peerB->name() == u"Different Account"_q
                && s->peerA->hasPersonalPhoto() && !s->peerB->hasPersonalPhoto()
                && s->peerA->userpicPhotoId() == 71 && s->peerB->userpicPhotoId() == 71
                && s->peerA->userpicLocation().file().cacheKey() == s->peerB->userpicLocation().file().cacheKey()
                && &s->a->session().data().cache() != &s->b->session().data().cache()
                && s->cacheOwnA && s->cacheOwnB
                && ContainsMarker(Paint(s->peerA, s->photoView))
                && Initials(Paint(s->peerB, s->accountBView), s->peerB);
            Check(s->initialAvatarPersistence, u"actual account-local avatar metadata/cache restored"_q);
            const auto actualInitials = Paint(s->peerB, s->accountBView);
            auto blank = actualInitials;
            blank.fill(QColor(19, 23, 29));
            auto shifted = blank;
            {
                auto painter = QPainter(&shifted);
                painter.drawImage(QPoint(shifted.width() / 3, 0), actualInitials);
            }
            Control(s, "avatar_initials_oracle", Initials(actualInitials, s->peerB)
                && !Initials(blank, s->peerB) && !Initials(shifted, s->peerB));
            if (s->phase == u"restart"_q) {
                Record(s, "account_restart_persistence", s->accountFoundA && s->accountFoundB
                    && s->initialAvatarPersistence
                    && Main::IsStrictMuted(s->peerA) && !Main::IsStrictMuted(s->peerB));
            }
            // These mutations happen only AFTER the second process observed
            // the stored contrast; a missing restore can never be reseeded.
            s->a->session().strictMute().set(s->peerA, false);
            s->b->session().strictMute().set(s->peerB, false);
            s->ready = s->initialAvatarPersistence;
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
            const auto label = tr::lng_strict_mute_enable(tr::now);
            s->action = nullptr;
            s->strictMuteActionCount = 0;
            // Build the actual public dialogs-entry menu. Its private strict-
            // mute helper is intentionally not an external callable symbol.
            Window::FillDialogsEntryMenu(controller, {
                .key = s->history,
                .section = Dialogs::EntryState::Section::ContextMenu,
            }, Window::PeerMenuCallback([s, add, label](Ui::Menu::MenuCallback::Args &&args) {
                const auto item = add(std::move(args));
                if (item && !item->isSeparator() && item->text() == label) {
                    s->action = item;
                    ++s->strictMuteActionCount;
                }
                return item;
            }));
            const auto exactAction = s->strictMuteActionCount == 1 && s->action;
            Check(exactAction, u"actual dialogs menu has exactly one strict-mute enable action"_q);
            if (exactAction) s->action->trigger();
        },
        .until = [=] {
            const auto box = FindFirst<Ui::GenericBox>(Core::App().activePrimaryWindow()->widget());
            return BoxButtonReady(box, tr::lng_strict_mute_enable(tr::now));
        },
        .then = [=] {
            const auto box = FindFirst<Ui::GenericBox>(Core::App().activePrimaryWindow()->widget());
            const auto clicked = ClickBoxButton(box, tr::lng_strict_mute_enable(tr::now));
            Record(s, "strict_mute_menu", s->strictMuteActionCount == 1
                && clicked && Main::IsStrictMuted(s->peerA));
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
    for (const auto surface : {AvatarSurface::Chat, AvatarSurface::Profile, AvatarSurface::Menu}) {
        AppendAvatarSurface(runner, s, surface);
    }
    runner->add({
        .name = u"fork acceptance: actual avatar surfaces complete"_q,
        .skipReason = [=] { return Unavailable(s); },
        .then = [=] {
            auto personal = true, initials = true, late = true, restored = true;
            for (auto i = 0; i != 3; ++i) {
                personal &= s->surfacePersonal[i];
                initials &= s->surfaceInitials[i];
                late &= s->surfaceLate[i];
                restored &= s->surfaceRestored[i];
            }
            Control(s, "personal_photo_pixels", personal);
            Record(s, "personal_avatars", personal && initials && restored);
            Record(s, "profile_avatar_pixels", s->surfacePersonal[1] && s->surfaceInitials[1] && s->surfaceRestored[1]);
            Record(s, "avatar_late_completion", late);
            if (s->avatarMenu) s->avatarMenu->closeBox();
            s->avatarMenu = nullptr;
            Core::App().domain().activate(s->b);
            OpenAvatarSurface(s, AvatarSurface::Chat, s->peerB);
            ReadCachedPhotos(s);
        },
    });
    runner->add({
        .name = u"fork acceptance: switched B keeps remote policy and own warm cache"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return s->cacheReadA && s->cacheReadB && AvatarSurfaceReady(s); },
        .then = [=] {
            auto poisoned = s->peerB->createUserpicView();
            poisoned.cloud = s->photoView.cloud;
            poisoned.cached = Paint(s->peerA, s->photoView);
            s->switchB = Core::App().domain().active().session().userId() == UserId(kSelfB)
                && !Main::IsStrictMuted(s->peerB) && !s->peerB->hasPersonalPhoto()
                && s->cacheOwnB && ContainsMarker(poisoned.cached)
                && Initials(Paint(s->peerB, poisoned), s->peerB)
                && SurfaceInitials(s, s->peerB);
            Check(s->switchB, u"post-switch B initials/cache/settings isolation"_q);
            Core::App().domain().activate(s->a);
            OpenAvatarSurface(s, AvatarSurface::Chat, s->peerA);
            ReadCachedPhotos(s);
        },
    });
    runner->add({
        .name = u"fork acceptance: switched A restores its personal photo and settings"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return s->cacheReadA && s->cacheReadB && AvatarSurfaceReady(s); },
        .then = [=] {
            s->switchA = Core::App().domain().active().session().userId() == UserId(kSelfA)
                && Main::IsStrictMuted(s->peerA) && s->peerA->hasPersonalPhoto()
                && s->cacheOwnA && ContainsMarker(Paint(s->peerA, s->photoView))
                && SurfaceMarker(s);
            Record(s, "account_isolation", s->initialAvatarPersistence && s->switchA && s->switchB);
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
        .name = u"fork acceptance: muted incoming call stays silent"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return !Core::App().calls().currentCall(); },
        .then = [=] {
            auto &session = s->a->session();
            auto &calls = Core::App().calls();
            session.strictMute().set(s->peerA, true);
            s->mutedCallSoundBefore = calls.forkAcceptanceSoundEvents();
            InjectIncoming(&session, kOther, 810001);
            const auto call = calls.currentCall();
            s->mutedCallSilent = call && call->incomingNotificationsSuppressed()
                && !call->forkAcceptanceWaitingTrack() && !calls.hasVisiblePanel(&session);
            Check(s->mutedCallSilent, u"muted incoming call has no waiting track or panel"_q);
            if (call) {
                call->forkAcceptanceInjectState(Calls::Call::ExchangingKeys);
                call->forkAcceptanceInjectState(Calls::Call::Busy);
                call->forkAcceptanceInjectState(Calls::Call::Ended);
            }
        },
    });
    runner->add({
        .name = u"fork acceptance: normal incoming call and mid-ring mute latch"_q,
        .skipReason = [=] { return Unavailable(s); },
        // Ended remains Instance::currentCall until the real delegate's queued
        // cleanup runs. Wait for that lifecycle, never replace/destroy a call in
        // the fixture or send the next incoming update while it is still busy.
        .until = [=] { return !Core::App().calls().currentCall(); },
        .then = [=] {
            auto &session = s->a->session();
            auto &calls = Core::App().calls();
            s->mutedCallNoSound = calls.forkAcceptanceSoundEvents() == s->mutedCallSoundBefore;
            Check(s->mutedCallNoSound, u"muted call transitions and cleanup produce no sound event"_q);
            session.strictMute().set(s->peerA, false);
            InjectIncoming(&session, kOther, 810002);
            const auto call = calls.currentCall();
            s->normalCallRings = call && !call->incomingNotificationsSuppressed()
                && call->forkAcceptanceWaitingTrack() && calls.hasVisiblePanel(&session);
            Control(s, "incoming_call_rings", s->normalCallRings);
            session.strictMute().set(s->peerA, true);
            s->midRingStopped = call && call->incomingNotificationsSuppressed()
                && !call->forkAcceptanceWaitingTrack() && !calls.hasVisiblePanel(&session);
            session.strictMute().set(s->peerA, false);
            s->midRingLatched = call && call->incomingNotificationsSuppressed()
                && !call->forkAcceptanceWaitingTrack() && !calls.hasVisiblePanel(&session);
            Check(s->midRingStopped && s->midRingLatched,
                u"mid-ring mute stops attention and remains latched after unmute"_q);
            if (call) call->forkAcceptanceInjectState(Calls::Call::Ended);
        },
    });
    runner->add({
        .name = u"fork acceptance: established call remains available"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return !Core::App().calls().currentCall(); },
        .then = [=] {
            auto &session = s->a->session();
            auto &calls = Core::App().calls();
            InjectIncoming(&session, kOther, 810003);
            const auto call = calls.currentCall();
            if (call) call->forkAcceptanceInjectState(Calls::Call::Established);
            session.strictMute().set(s->peerA, true);
            s->establishedCallExempt = call && !call->incomingNotificationsSuppressed()
                && call->state() == Calls::Call::Established && calls.hasVisiblePanel(&session);
            Check(s->establishedCallExempt, u"strict mute preserves an established call and its panel"_q);
            if (call) call->forkAcceptanceInjectState(Calls::Call::Ended);
        },
    });
    runner->add({
        .name = u"fork acceptance: outgoing call remains available and audible"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return !Core::App().calls().currentCall(); },
        .then = [=] {
            auto &session = s->a->session();
            auto &calls = Core::App().calls();
            calls.forkAcceptanceCreateOutgoing(s->peerA);
            const auto call = calls.currentCall();
            s->outgoingCallSoundBefore = calls.forkAcceptanceSoundEvents();
            const auto outgoing = call && call->type() == Calls::Call::Type::Outgoing
                && !call->incomingNotificationsSuppressed();
            // createCall starts in WaitingUserConfirmation, which inCall()
            // intentionally excludes even while its confirmation panel exists.
            // Observe the active outgoing panel and connecting sound only after
            // the genuine state transition, without requesting permissions.
            if (call) call->forkAcceptanceInjectState(Calls::Call::ExchangingKeys);
            s->outgoingCallExempt = outgoing && call->state() == Calls::Call::ExchangingKeys
                && !call->incomingNotificationsSuppressed() && calls.hasVisiblePanel(&session)
                && calls.forkAcceptanceSoundEvents() > s->outgoingCallSoundBefore;
            Check(s->outgoingCallExempt, u"strict mute preserves outgoing panel and connecting sound"_q);
            if (call) call->forkAcceptanceInjectState(Calls::Call::Ended);
        },
    });
    runner->add({
        .name = u"fork acceptance: observe final call cleanup and complete mute matrix"_q,
        .skipReason = [=] { return Unavailable(s); },
        .until = [=] { return !Core::App().calls().currentCall(); },
        .then = [=] {
            auto &calls = Core::App().calls();
            Record(s, "strict_mute_calls", s->mutedCallSilent && s->mutedCallNoSound
                && s->normalCallRings && s->midRingStopped && s->midRingLatched
                && s->establishedCallExempt && s->outgoingCallExempt
                && calls.forkAcceptanceSoundEvents() > s->outgoingCallSoundBefore
                && !calls.hasVisiblePanel(&s->a->session()));
        },
    });
    // Let normal Storage::Account timers flush before the runner's ordinary quit;
    // the driver relaunches the same disposable profile for the restart phase.
    runner->add({.name = u"fork acceptance: flush account-local persistence"_q,
        .skipReason = [=] { return Unavailable(s); },
        .run = [=] {
            for (const auto account : {s->a, s->b}) {
                const auto peer = (account == s->a) ? s->peerA : s->peerB;
                account->session().recentPeers().bump(peer);
                account->local().writeSearchSuggestions();
                account->local().writeMtpData();
                account->local().writeMtpConfig();
                account->local().writeSelf();
            }
            Core::App().domain().local().writeAccounts();
            s->flushStarted = crl::now();
        },
        .until = [=] { return crl::now() - s->flushStarted >= 3000; }});
}
} // namespace Test
