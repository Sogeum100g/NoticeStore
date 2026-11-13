// 앱의 실제 API 코드로 실제 FastAPI·PostgreSQL·워커를 부르는 E2E 여정입니다.
//
// 직접 실행하지 말고 backend/에서 실행기를 사용하세요.
//   python -m e2e.run_app_server_e2e
// 실행기가 일회용 DB, TLS API 서버, 워커, Google ID 토큰을 준비한 뒤
// --dart-define=E2E_CONFIG=<설정 파일>로 이 테스트를 실행합니다.
//
// 바꾸는 것은 기기 경계뿐입니다.
// - Google 로그인 플러그인 채널: 실행기가 서명한 ID 토큰을 돌려줍니다.
// - 보안 저장소·SharedPreferences: 메모리 구현을 씁니다.
// - HttpOverrides: 실행마다 만든 API 인증서만 신뢰합니다.
// AuthService, NoticeProvider, FavoriteService, SettingsProvider의 요청·응답
// 처리 코드는 앱과 같은 코드가 실제 HTTPS로 서버를 호출합니다.
//
// e2e/는 analyzer가 test/로 보지 않으므로 테스트 전용 mock API 경고를 끕니다.
// ignore_for_file: invalid_use_of_visible_for_testing_member
@Timeout(Duration(minutes: 5))
library;

import 'dart:convert';
import 'dart:io';

import 'package:clients/models/favorite_folder_model.dart';
import 'package:clients/providers/notice_provider.dart';
import 'package:clients/providers/settings_provider.dart';
import 'package:clients/services/auth_service.dart';
import 'package:clients/services/favorite_service.dart';
import 'package:clients/services/preferences_service.dart';
import 'package:flutter/services.dart';
import 'package:flutter_dotenv/flutter_dotenv.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _configPath = String.fromEnvironment('E2E_CONFIG');
const _googleChannel = MethodChannel('plugins.flutter.io/google_sign_in');
const _alias = 'E2E 학과 공지';

class _E2eConfig {
  _E2eConfig(Map<String, dynamic> json)
    : apiHost = json['api_host'] as String,
      tlsCertPath = json['tls_cert_path'] as String,
      googleClientId = json['google_client_id'] as String,
      users = (json['users'] as List).cast<Map<String, dynamic>>(),
      fixtureSiteUrl = json['fixture_site_url'] as String,
      fixtureTitles = (json['fixture_notice_titles'] as List).cast<String>();

  final String apiHost;
  final String tlsCertPath;
  final String googleClientId;
  final List<Map<String, dynamic>> users;
  final String fixtureSiteUrl;
  final List<String> fixtureTitles;

  Map<String, dynamic> get primary => users[0];
  Map<String, dynamic> get secondary => users[1];
}

/// 실행기가 만든 API 인증서만 신뢰합니다 (운영처럼 HTTPS 검증을 유지).
class _TrustE2eServer extends HttpOverrides {
  _TrustE2eServer(this.certPath);

  final String certPath;

  @override
  HttpClient createHttpClient(SecurityContext? context) {
    final trusted = SecurityContext(withTrustedRoots: false)
      ..setTrustedCertificates(certPath);
    return super.createHttpClient(trusted);
  }
}

/// google_sign_in 플러그인 채널이 [user]의 ID 토큰을 돌려주게 합니다.
void _useGoogleAccount(Map<String, dynamic> user) {
  TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
      .setMockMethodCallHandler(_googleChannel, (call) async {
        switch (call.method) {
          case 'signIn':
          case 'signInSilently':
            return <String, dynamic>{
              'email': user['email'],
              'id': user['sub'],
              'displayName': null,
              'photoUrl': null,
              'idToken': user['id_token'],
              'serverAuthCode': null,
            };
          case 'getTokens':
            return <String, dynamic>{
              'idToken': user['id_token'],
              'accessToken': 'e2e-google-access-token',
            };
          case 'isSignedIn':
            return true;
          default: // init, signOut, disconnect, clearAuthCache
            return null;
        }
      });
}

/// 앱의 로그인 버튼과 같은 경로(AuthService.signInWithGoogle)로 로그인합니다.
Future<void> _signInAs(Map<String, dynamic> user) async {
  _useGoogleAccount(user);
  // GoogleSignIn은 인스턴스마다 현재 사용자를 캐시하므로 계정마다 새로 만듭니다.
  final signedIn = await AuthService().signInWithGoogle();
  expect(signedIn, isNotNull, reason: '${user['email']} 로그인 실패');
  expect(signedIn!.email, user['email']);
  expect(await PreferencesService.getAuthToken(), isNotEmpty);
}

List<String> _titles(NoticeProvider provider) =>
    (provider.notices[_alias] ?? const [])
        .map((notice) => notice['title'] as String)
        .toList();

FavoriteFolder? _findFolder(List<FavoriteFolder> tree, String name) {
  for (final folder in tree) {
    if (folder.folderName == name) return folder;
    final nested = _findFolder(folder.subFolders, name);
    if (nested != null) return nested;
  }
  return null;
}

void main() {
  if (_configPath.isEmpty) {
    test(
      '앱-서버 E2E',
      () {},
      skip: 'backend/에서 python -m e2e.run_app_server_e2e 로 실행하세요.',
    );
    return;
  }

  TestWidgetsFlutterBinding.ensureInitialized();
  final config = _E2eConfig(
    jsonDecode(File(_configPath).readAsStringSync()) as Map<String, dynamic>,
  );

  late NoticeProvider notices;
  late FavoriteService favorites;
  late int siteId;
  late int keptNoticeId;

  setUpAll(() {
    HttpOverrides.global = _TrustE2eServer(config.tlsCertPath);
    dotenv.testLoad(
      fileInput:
          'IP_ADDRESS=${config.apiHost}\n'
          'GOOGLE_WEB_CLIENT_ID=${config.googleClientId}\n',
    );
    SharedPreferences.setMockInitialValues({});
    FlutterSecureStorage.setMockInitialValues({});
    notices = NoticeProvider();
    favorites = FavoriteService();
  });

  setUp(() {
    // 테스트 바인딩이 HTTP를 가짜 응답으로 바꾸지 않도록 매번 다시 지정합니다.
    HttpOverrides.global = _TrustE2eServer(config.tlsCertPath);
  });

  test('Google 로그인으로 가입하고 프로필을 읽는다', () async {
    await _signInAs(config.primary);

    final profile = await AuthService().fetchUserProfile();
    expect(profile, isNotNull);
    expect(profile!.email, config.primary['email']);
    expect(profile.provider, 'google');
    expect(profile.isNotificationEnabled, isFalse);
  });

  test('닉네임과 전체 알림 설정을 바꾸면 서버 프로필에 반영된다', () async {
    expect(await AuthService().updateNicknameOnServer('이투이'), isTrue);

    final settings = SettingsProvider();
    await settings.updateSettings(isNotificationEnabled: true);
    expect(
      settings.settings.isNotificationEnabled,
      isTrue,
      reason: '서버 동기화가 실패하면 앱은 설정을 되돌립니다.',
    );

    final profile = await AuthService().fetchUserProfile();
    expect(profile!.nickname, '이투이');
    expect(profile.isNotificationEnabled, isTrue);
  });

  test('사이트를 등록하면 워커가 수집을 끝내고 공지가 피드에 들어온다', () async {
    int? acceptedSiteId;
    final result = await notices.registerNewSite(
      config.fixtureSiteUrl,
      _alias,
      onSiteAccepted: (id) => acceptedSiteId = id,
    );
    expect(result, anyOf('PENDING', 'SUCCESS'));
    expect(acceptedSiteId, isNotNull);
    siteId = acceptedSiteId!;

    final deadline = DateTime.now().add(const Duration(seconds: 90));
    final registration = await notices.waitForSiteRegistration(
      siteId,
      pollInterval: const Duration(seconds: 1),
      shouldContinue: () => DateTime.now().isBefore(deadline),
    );
    expect(registration, 'SUCCESS');

    expect(notices.getSiteId(_alias), siteId);
    expect(_titles(notices), unorderedEquals(config.fixtureTitles));
    for (final notice in notices.notices[_alias]!) {
      expect(notice['url'], startsWith(config.fixtureSiteUrl));
    }
  });

  test('구독을 확인하면 새 소식 표시가 서버에서도 지워진다', () async {
    expect(notices.isSiteNew(_alias), isTrue);
    await notices.markAsRead(_alias);
    await notices.fetchNoticesFromServer();
    expect(notices.isSiteNew(_alias), isFalse);
    expect(notices.notices[_alias]!.where(notices.isNoticeNew), isEmpty);
  });

  test('구독별 알림을 켜면 다시 불러와도 유지된다', () async {
    expect(await notices.setSubscriptionNotificationEnabled(_alias, true), isTrue);
    await notices.fetchNoticesFromServer();
    expect(notices.isSubscriptionNotificationEnabled(_alias), isTrue);
  });

  test('공지를 숨기면 다시 불러와도 피드에 나오지 않는다', () async {
    final list = notices.notices[_alias]!;
    final hidden = list.first;
    keptNoticeId = list.last['notice_id'] as int;
    final token = (await PreferencesService.getAuthToken())!;

    await notices.deleteIndividualNotice(_alias, hidden['notice_id'] as int, token);
    await notices.fetchNoticesFromServer();

    expect(_titles(notices), isNot(contains(hidden['title'])));
    expect(_titles(notices), hasLength(config.fixtureTitles.length - 1));
  });

  test('즐겨찾기 폴더·공지·키워드를 관리한다', () async {
    expect(await favorites.createFolder('E2E 보관함'), isTrue);
    var tree = await favorites.getFoldersTree();
    final root = _findFolder(tree, 'E2E 보관함');
    expect(root, isNotNull);

    expect(
      await favorites.createFolder('장학', parentFolderId: root!.folderId),
      isTrue,
    );
    expect(await favorites.createFolder('E2E 두 번째'), isTrue);
    tree = await favorites.getFoldersTree();
    final child = _findFolder(tree, '장학');
    final second = _findFolder(tree, 'E2E 두 번째');
    expect(child?.parentFolderId, root.folderId);

    expect(await favorites.renameFolder(child!.folderId, '장학금'), isTrue);
    expect(await favorites.addNoticeToFolder(root.folderId, keptNoticeId), isTrue);
    expect(await favorites.addFolderKeyword(root.folderId, '수강 신청'), isTrue);
    expect(
      await favorites.updateFolderOrder([second!.folderId, root.folderId]),
      isTrue,
    );

    tree = await favorites.getFoldersTree();
    expect(tree.map((f) => f.folderName).toList(), ['E2E 두 번째', 'E2E 보관함']);
    final saved = _findFolder(tree, 'E2E 보관함')!;
    expect(saved.subFolders.map((f) => f.folderName), ['장학금']);
    expect(saved.notices.map((n) => n.noticeId), [keptNoticeId]);
    expect(saved.keywords, ['수강 신청']);

    // 공백·한글 키워드는 URL 인코딩된 경로로 삭제됩니다.
    expect(await favorites.removeFolderKeyword(root.folderId, '수강 신청'), isTrue);
    expect(
      await favorites.removeNoticeFromFolder(root.folderId, keptNoticeId),
      isTrue,
    );
    expect(await favorites.deleteFolder(second.folderId), isTrue);

    tree = await favorites.getFoldersTree();
    final cleaned = _findFolder(tree, 'E2E 보관함')!;
    expect(cleaned.keywords, isEmpty);
    expect(cleaned.notices, isEmpty);
    expect(_findFolder(tree, 'E2E 두 번째'), isNull);
  });

  test('다른 사용자는 첫 사용자의 구독·폴더를 볼 수 없다', () async {
    await _signInAs(config.secondary);

    final otherNotices = NoticeProvider();
    await otherNotices.fetchNoticesFromServer();
    expect(otherNotices.notices, isEmpty);
    expect(
      await otherNotices.waitForSiteRegistration(
        siteId,
        shouldContinue: () => true,
      ),
      'SITE_NOT_FOUND',
    );
    expect(await favorites.getFoldersTree(), isEmpty);

    await _signInAs(config.primary);
  });

  test('구독을 해지하면 피드에서 사라진다', () async {
    expect(await notices.deleteSubscription(_alias), isTrue);
    await notices.fetchNoticesFromServer();
    expect(notices.notices.containsKey(_alias), isFalse);
  });

  test('회원 탈퇴 후에는 같은 토큰으로 프로필을 읽을 수 없다', () async {
    expect(await AuthService().deleteAccount(), isTrue);
    expect(await AuthService().fetchUserProfile(), isNull);
  });
}
