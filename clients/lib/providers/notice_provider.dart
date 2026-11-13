import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';

import '../services/preferences_service.dart';
import '../core/utils/notice_chronology.dart';

import 'package:flutter_dotenv/flutter_dotenv.dart';

// 1. 클래스 상단 혹은 전역에 storage 인스턴스 생성
const storage = FlutterSecureStorage();

// 💡 1. Isolate에서 실행될 최상위 파싱 함수 (클래스 외부에 위치해야 합니다)
// 💡 백그라운드 스레드(Isolate)에서 실행될 독립적인 함수입니다.
// Isolate는 단 하나의 인자만 받을 수 있으므로 Map을 이용해 필요한 데이터를 묶어서 전달받습니다.
// 💡 1. Isolate에서 실행될 최상위 파싱 함수 (클래스 외부에 위치해야 합니다)
// 💡 백그라운드 스레드(Isolate)에서 실행될 독립적인 함수입니다.
Map<String, List<Map<String, dynamic>>> _parseNoticesInBackground(
  Map<String, dynamic> args,
) {
  // 1. 전달받은 데이터 압축 해제
  final String responseBody = args['responseBody'];
  // 주의: 이전 단계(fetchNoticesFromServer)에서 siteStatusMap의 Key를
  // 반드시 url이 아닌 site_id(String)로 변경해서 넘겨주어야 이 코드가 정상 작동합니다.
  final Map<String, dynamic> siteStatusMap = args['siteStatusMap'];
  final Map<String, List<Map<String, dynamic>>> grouped = args['grouped'];

  // 2. 무거운 JSON 디코딩 수행
  final responseData = json.decode(responseBody);
  List<dynamic> fetchedNotices = responseData['notices'] ?? [];

  // 3. 데이터 가공 및 그룹화 수행
  for (var rawItem in fetchedNotices) {
    // Map<String, dynamic>으로 안전하게 캐스팅
    Map<String, dynamic> item = Map<String, dynamic>.from(rawItem);

    // 💡 [핵심 수정 1] 개별 상세 주소(url)가 아닌, 부모 사이트의 고유 식별자(site_id)를 추출합니다.
    String siteIdStr = item['site_id']?.toString() ?? "";

    // 폴더 이름(siteTitle)의 안전망(Fallback)을 설정합니다.
    // 절대 url을 기본값으로 쓰면 안 됩니다. (무한 증식 방지)
    String siteTitle = "알 수 없는 사이트 ($siteIdStr)";

    // 💡 [핵심 수정 2] 전달받은 siteStatusMap(site_id 기준)을 활용하여 부모 정보 병합
    if (siteStatusMap.containsKey(siteIdStr)) {
      // alias(별칭)가 있으면 최우선으로 사용하고, 없으면 부모의 원래 목록 url을 폴더명으로 씁니다.
      siteTitle =
          siteStatusMap[siteIdStr]['alias'] ??
          siteStatusMap[siteIdStr]['url'].toString();
    }

    // 💡 [핵심 수정 3] 찾아낸 올바른 폴더명(siteTitle)으로 그룹화 맵에 추가합니다.
    grouped.putIfAbsent(siteTitle, () => []).add(item);
  }

  // 전체 응답 파싱과 사이트별 최신순 정렬을 백그라운드에서 함께 처리합니다.
  return grouped.map(
    (siteName, notices) =>
        MapEntry(siteName, NoticeChronology.sortedNewestFirst(notices)),
  );
}

class NoticeProvider with ChangeNotifier {
  // --- 1. 관리 변수 명세 (전부 반영) ---
  int _selectedIndex = 2;
  bool _isLoading = true;
  bool _isDataLoaded = false;
  bool _hasFetchedNoticesFromServer = false;
  String _searchQuery = "";
  String? _pendingUrl;
  String? _ipAddress = dotenv.env['IP_ADDRESS'];

  Timer? _saveTimer; // 💡 디바운스를 위한 타이머
  Future<void>? _fetchInFlight;

  Map<String, List<Map<String, dynamic>>> _favoriteFolders = {};
  Map<String, List<String>> _siteKeywords = {}; // 사이트별 키워드
  Map<String, List<Map<String, dynamic>>> _notices = {}; // 구독 공지
  Map<String, List<String>> _folderKeywords = {}; // 폴더별 키워드
  // 구독 폴더별 표시 개수/날짜 제한 설정. {'type': 'count'|'date', 'value': int|ISO8601 String}
  Map<String, Map<String, dynamic>> _displayLimits = {};
  // 💡 사이트 별명을 키로 하여 {site_id, has_new}를 저장하는 맵 추가
  Map<String, Map<String, dynamic>> _siteMetadata = {};
  List<int> _subscriptionOrder = [];
  bool _isSubscriptionOrderLoaded = false;
  Future<List<int>>? _subscriptionOrderLoadInFlight;
  // 폴더를 연 동안에는 방금 읽음 처리된 카드의 NEW 마크를 보여줍니다.
  final Map<String, Set<int>> _newBadgeHighlights = {};
  int? _pendingSubscriptionSiteId;

  // --- Getters ---
  int get selectedIndex => _selectedIndex;
  bool get isLoading => _isLoading;
  String get searchQuery => _searchQuery;
  Map<String, List<Map<String, dynamic>>> get favoriteFolders =>
      _favoriteFolders;
  Map<String, List<Map<String, dynamic>>> get notices => _notices;
  Map<String, List<String>> get folderKeywords => _folderKeywords;
  String? get pendingUrl => _pendingUrl;
  int? get pendingSubscriptionSiteId => _pendingSubscriptionSiteId;

  // 폴더별 표시 제한 조회 및 적용
  Map<String, dynamic>? getDisplayLimit(String siteName) =>
      _displayLimits[siteName];

  /// 표시 제한이 설정된 폴더의 공지 목록을 화면에 보여줄 만큼만 잘라냅니다.
  /// (목록은 이미 최신순으로 정렬되어 있다고 가정합니다.)
  List<Map<String, dynamic>> applyDisplayLimit(
    String siteName,
    List<Map<String, dynamic>> notices,
  ) {
    final limit = _displayLimits[siteName];
    if (limit == null) return notices;

    if (limit['type'] == 'count') {
      final int? count = _parseId(limit['value']);
      if (count == null || count <= 0) return notices;
      return notices.take(count).toList();
    }

    if (limit['type'] == 'date') {
      final DateTime? cutoff = DateTime.tryParse(limit['value'].toString());
      if (cutoff == null) return notices;
      return notices.where((notice) {
        final date = NoticeChronology.effectiveDate(notice);
        // 날짜를 알 수 없는 공지는 판단할 수 없으므로 그대로 표시합니다.
        return date == null || !date.isBefore(cutoff);
      }).toList();
    }

    return notices;
  }

  Future<void> setDisplayLimitCount(String siteName, int count) async {
    _displayLimits[siteName] = {'type': 'count', 'value': count};
    notifyListeners();
    await PreferencesService.saveDisplayLimits(_displayLimits);
  }

  Future<void> setDisplayLimitDate(String siteName, DateTime cutoff) async {
    _displayLimits[siteName] = {
      'type': 'date',
      'value': cutoff.toIso8601String(),
    };
    notifyListeners();
    await PreferencesService.saveDisplayLimits(_displayLimits);
  }

  Future<void> clearDisplayLimit(String siteName) async {
    if (_displayLimits.remove(siteName) != null) {
      notifyListeners();
      await PreferencesService.saveDisplayLimits(_displayLimits);
    }
  }

  // 서버의 폴더 상태와 카드별 상태 중 하나라도 새 항목이면 폴더에 빨간 점을 표시합니다.
  // 두 응답이 아주 짧은 시간차로 도착해도 표시가 누락되지 않도록 둘 다 확인합니다.
  bool isSiteNew(String alias) {
    final bool serverHasNew = _siteMetadata[alias]?['has_new'] == true;
    final bool hasNewCard = _notices[alias]?.any(isNoticeNew) ?? false;
    return serverHasNew || hasNewCard;
  }

  bool isNoticeNew(Map<String, dynamic> notice) => notice['is_new'] == true;

  bool shouldShowNewBadge(String siteName, Map<String, dynamic> notice) {
    final int? noticeId = _parseId(notice['notice_id']);
    return isNoticeNew(notice) ||
        (noticeId != null &&
            (_newBadgeHighlights[siteName]?.contains(noticeId) ?? false));
  }

  void clearNewBadgeHighlights(String siteName) {
    if (_newBadgeHighlights.remove(siteName) != null) {
      notifyListeners();
    }
  }

  // 특정 사이트의 ID를 가져오는 Getter. 이전 버전에서 저장한 캐시에는
  // 메타데이터가 없을 수 있으므로 공지 데이터의 site_id도 안전망으로 사용합니다.
  int? getSiteId(String alias) {
    final int? metadataSiteId = _parseSiteId(_siteMetadata[alias]?['site_id']);
    if (metadataSiteId != null) return metadataSiteId;

    for (final notice in _notices[alias] ?? const <Map<String, dynamic>>[]) {
      final int? noticeSiteId = _parseSiteId(notice['site_id']);
      if (noticeSiteId != null) return noticeSiteId;
    }
    return null;
  }

  String? getAliasBySiteId(int siteId) => _getAliasBySiteId(siteId);

  bool isSubscriptionNotificationEnabled(String alias) =>
      _siteMetadata[alias]?['notification_enabled'] == true;

  Future<bool> setSubscriptionNotificationEnabled(
    String alias,
    bool enabled,
  ) async {
    final int? siteId = getSiteId(alias);
    final String? token = await PreferencesService.getAuthToken();
    if (siteId == null || token == null || token.isEmpty) return false;

    final metadata = _siteMetadata[alias];
    if (metadata == null) return false;
    final bool previous = metadata['notification_enabled'] == true;
    metadata['notification_enabled'] = enabled;
    notifyListeners();
    await PreferencesService.saveSiteMetadata(_siteMetadata);

    try {
      final response = await http.patch(
        Uri.parse(
          'https://${_ipAddress}/v1/subscriptions/$siteId/notification',
        ),
        headers: {
          'Authorization': 'Bearer $token',
          'Content-Type': 'application/json',
        },
        body: jsonEncode({'notification_enabled': enabled}),
      );
      if (response.statusCode == 200) return true;
    } catch (e) {
      debugPrint('구독 알림 설정 실패: $e');
    }

    metadata['notification_enabled'] = previous;
    notifyListeners();
    await PreferencesService.saveSiteMetadata(_siteMetadata);
    return false;
  }

  void openSubscriptionFromNotification(int siteId) {
    _pendingSubscriptionSiteId = siteId;
    _searchQuery = '';
    _selectedIndex = 1;
    notifyListeners();
  }

  void consumePendingSubscriptionSiteId() {
    _pendingSubscriptionSiteId = null;
  }

  // 문의하기 화면의 사이트 선택 목록에서 사용하는 사이트별 메타데이터
  List<Map<String, dynamic>> get inquirySiteMetadata =>
      _siteMetadata.values.toList(growable: false);

  // 외부에서 URL을 주입할 때 호출
  void setPendingUrl(String url) {
    _pendingUrl = url;
    notifyListeners();
  }

  // URL을 소모(화면에 반영)했을 때 호출
  void consumePendingUrl() {
    _pendingUrl = null;
    // 여기서는 굳이 notifyListeners를 하지 않아도 됩니다 (필요 시 추가)
  }

  // --- 2. 초기화 및 로드 함수 ---

  // --- 1. 초기화 (빌드 충돌 방지) ---
  Future<void> loadSavedData() async {
    // 💡 즉시 상태를 변경하지 않고 다음 렌더링 사이클로 미룹니다.
    Future.microtask(() {
      _isLoading = true;
      notifyListeners();
    });

    final data = await PreferencesService.loadFavorites();
    _favoriteFolders = data['folders'] ?? {};
    _folderKeywords = data['keywords'] ?? {};
    _displayLimits = await PreferencesService.loadDisplayLimits();
    await _ensureSubscriptionOrderLoaded();
    final savedNotices = await PreferencesService.loadNotices();
    final savedSiteMetadata = await PreferencesService.loadSiteMetadata();
    // 자동 로그인 중 시작된 서버 동기화가 먼저 끝났다면 최신 값을
    // 오래된 로컬 캐시로 덮어쓰지 않습니다.
    if (_siteMetadata.isEmpty) {
      _siteMetadata = savedSiteMetadata;
    }
    if (!_hasFetchedNoticesFromServer) {
      _notices = _applySubscriptionOrder(
        _sortNoticeGroups(savedNotices),
        _siteMetadata,
      );
    }

    _isLoading = false;
    _isDataLoaded = true;
    notifyListeners();
  }

  // 서버에서 최신 공지 가져오기
  // providers/notice_provider.dart
  // --- 2. 네트워크 호출 및 파싱 (Isolate 적용) ---
  Future<void> fetchNoticesFromServer() {
    final runningFetch = _fetchInFlight;
    if (runningFetch != null) return runningFetch;

    final fetch = _fetchNoticesFromServer();
    _fetchInFlight = fetch;
    return fetch.whenComplete(() {
      if (identical(_fetchInFlight, fetch)) {
        _fetchInFlight = null;
      }
    });
  }

  Future<void> _fetchNoticesFromServer() async {
    try {
      await _ensureSubscriptionOrderLoaded();
      final String? token = await storage.read(key: "jwt_token");
      if (token == null) return;

      final Map<String, String> headers = {
        'Authorization': 'Bearer $token',
        'Content-Type': 'application/json',
      };

      // 1. 구독 중인 사이트 상태 가져오기
      final statusResponse = await http.get(
        Uri.parse('https://${_ipAddress}/v1/subscriptions_sites'),
        headers: headers,
      );

      Map<String, List<Map<String, dynamic>>> grouped = {};
      // 💡 Isolate로 넘기기 위해 타입을 Map<String, dynamic>으로 설정합니다.
      Map<String, dynamic> siteStatusMap = {};
      final Map<String, Map<String, dynamic>> nextSiteMetadata = {};

      if (statusResponse.statusCode == 200) {
        final List<dynamic> siteData =
            json.decode(statusResponse.body)['sites'] ?? [];

        for (var s in siteData) {
          String siteName = s['alias'] ?? s['url'].toString();

          grouped[siteName] = []; // 폴더 미리 초기화

          nextSiteMetadata[siteName] = {
            'site_id': s['site_id'],
            'has_new': s['has_new'] ?? false,
            'notification_enabled': s['notification_enabled'] ?? false,
            'alias': s['alias'] ?? siteName,
            'url': s['url'],
            // 💡 백엔드가 아직 crawl_status/error_code를 내려주지 않으므로 기본값(active)으로 처리합니다.
            'crawl_status': s['crawl_status'] ?? 'active',
            'error_code': s['error_code'],
            'error_message': s['error_message'],
          };
          // 💡 [수정] url 대신 site_id를 Key로 사용합니다. (타입 오류 방지를 위해 String 변환)
          siteStatusMap[s['site_id'].toString()] = s;
        }

        // 공지 API의 성공 여부와 무관하게 삭제/읽음 처리에 필요한 식별자를
        // 구독 목록 응답 즉시 반영합니다.
        _siteMetadata = nextSiteMetadata;
        notifyListeners();
        await PreferencesService.saveSiteMetadata(_siteMetadata);
      }

      // 2. 전체 공지 데이터 가져오기
      final response = await http.get(
        Uri.parse('https://${_ipAddress}/v1/notices'),
        headers: headers,
      );

      if (response.statusCode == 200) {
        // 💡 [핵심 최적화] 메인 스레드를 멈추지 않고 백그라운드에서 파싱을 지시합니다.
        final parsedGrouped = await compute(_parseNoticesInBackground, {
          'responseBody': response.body,
          'siteStatusMap': siteStatusMap,
          'grouped': grouped, // 1번에서 초기화한 빈 폴더 구조도 함께 넘깁니다.
        });

        // 파싱이 끝나면 메인 스레드로 돌아와 상태를 업데이트합니다.
        _notices = _applySubscriptionOrder(parsedGrouped, nextSiteMetadata);
        _hasFetchedNoticesFromServer = true;
        await _saveCurrentSubscriptionOrder();
        notifyListeners();
        await Future.wait([
          PreferencesService.saveNotices(_notices),
          PreferencesService.saveSiteMetadata(_siteMetadata),
        ]);
      }
    } catch (e) {
      debugPrint("❌ 공지 로딩 에러: $e");
    }
  }

  // --- 3. 비즈니스 로직 함수 (명세 반영) ---

  // --- 3. UI 조작 메서드들 (Debounce 적용) ---
  void addNoticeToFolder(String folderName, Map<String, dynamic> notice) {
    _favoriteFolders[folderName]?.add(notice);
    notifyListeners();
    _debouncedSaveToLocal(); // 💡
  }

  // 공지 이동
  void moveNoticeToOtherFolder(
    String fromFolder,
    String toFolder,
    Map<String, dynamic> notice,
  ) {
    if (fromFolder == toFolder) return;
    _favoriteFolders[fromFolder]?.removeWhere(
      (item) => item['notice_id'] == notice['notice_id'],
    );
    _favoriteFolders[toFolder]?.add(notice);
    notifyListeners();
    _debouncedSaveToLocal(); // 💡
  }

  // --- 4. 디스크 I/O 최적화 (Debouncing) ---
  void _debouncedSaveToLocal() {
    if (!_isDataLoaded) return;

    // 타이머가 이미 돌고 있다면 취소하고 새로 시작 (연속 호출 시 마지막 호출만 실행됨)
    if (_saveTimer?.isActive ?? false) _saveTimer!.cancel();

    _saveTimer = Timer(const Duration(seconds: 2), () async {
      await PreferencesService.saveNotices(_notices);
      await PreferencesService.saveFavorites(
        folders: _favoriteFolders,
        keywords: _folderKeywords,
      );
      debugPrint("💾 [Provider] 로컬 저장 완료 (디바운스 적용)");
    });
  }

  // 구독 탭 이름 변경 (async인 이유: SharedPreferences 파일 쓰기 때문)
  Future<void> renameSubscriptionAlias(String oldName, String newName) async {
    if (oldName == newName || newName.isEmpty || _notices.containsKey(newName))
      return;

    final data = _notices.remove(oldName);
    if (data != null) {
      _notices[newName] = data;
      final metadata = _siteMetadata.remove(oldName);
      if (metadata != null) _siteMetadata[newName] = metadata;
      final highlights = _newBadgeHighlights.remove(oldName);
      if (highlights != null) _newBadgeHighlights[newName] = highlights;
      final displayLimit = _displayLimits.remove(oldName);
      if (displayLimit != null) {
        _displayLimits[newName] = displayLimit;
        await PreferencesService.saveDisplayLimits(_displayLimits);
      }
      // SharedPreferences에 별명 영구 저장
      if (data.isNotEmpty) {
        await PreferencesService.saveAlias(data[0]['url'].toString(), newName);
      }
    }
    _saveToLocal();
    notifyListeners();
  }

  // 키워드 자동 분류
  void autoCategorizeToFavorites() {
    _folderKeywords.forEach((folderName, keywords) {
      if (keywords.isEmpty) return;
      _notices.forEach((site, noticeList) {
        for (var notice in noticeList) {
          String title = notice["title"].toString().toLowerCase();
          if (keywords.any((k) => title.contains(k.toLowerCase()))) {
            bool exists = _favoriteFolders[folderName]!.any(
              (item) => item['notice_id'] == notice['notice_id'],
            );
            if (!exists) _favoriteFolders[folderName]!.add(notice);
          }
        }
      });
    });
    _saveToLocal();
    notifyListeners();
  }

  // --- 공통: 로컬 저장 ---
  Future<void> _saveToLocal() async {
    if (!_isDataLoaded) return;
    await Future.wait([
      PreferencesService.saveNotices(_notices),
      PreferencesService.saveSiteMetadata(_siteMetadata),
      PreferencesService.saveFavorites(
        folders: _favoriteFolders,
        keywords: _folderKeywords,
      ),
    ]);
  }

  // 검색어 업데이트
  void updateSearchQuery(String query) {
    _searchQuery = query;
    notifyListeners();
  }

  // 탭 변경
  void setSelectedIndex(int index) {
    _selectedIndex = index;
    notifyListeners();
  }

  /// site_id를 기반으로 현재 메모리에 저장된 사이트 별명(alias)을 찾습니다.
  String? _getAliasBySiteId(int siteId) {
    try {
      // _siteMetadata의 모든 엔트리를 순회하며 site_id가 일치하는 Key(alias)를 찾습니다.
      return _siteMetadata.entries
          .firstWhere((entry) => _parseSiteId(entry.value['site_id']) == siteId)
          .key;
    } catch (e) {
      // 일치하는 ID가 없을 경우 null을 반환합니다.
      debugPrint("⚠️ [Provider] ID $siteId에 해당하는 별명을 찾을 수 없습니다.");
      return null;
    }
  }

  // --- 신규 데이터 수집 완료 시 처리 로직 ---
  void onFetchComplete(List<Map<String, dynamic>> fetchedData, int siteId) {
    // siteId를 통해 alias를 찾는 로직 추가 필요
    final String? alias = _getAliasBySiteId(siteId);
    if (alias == null) return;

    debugPrint("🚨 [Provider] 신규 데이터 수신: ${fetchedData.length}개 (별명: $alias)");

    if (fetchedData.isEmpty) return;

    // 1. 해당 별명을 키로 가지는 리스트가 없으면 생성
    if (!_notices.containsKey(alias)) {
      _notices[alias] = [];
    }

    // 2. 서버의 공지 ID를 우선 사용해 중복을 확인하고 신규 상태를 부여합니다.
    int addedCount = 0;
    for (final rawItem in fetchedData) {
      final item = Map<String, dynamic>.from(rawItem);
      final dynamic noticeId = item['notice_id'];
      final bool isAlreadyExist = _notices[alias]!.any((old) {
        if (noticeId != null) return old['notice_id'] == noticeId;
        return old['url'] == item['url'] && old['title'] == item['title'];
      });
      if (!isAlreadyExist) {
        item['site_id'] ??= siteId;
        item['is_new'] = true;
        _notices[alias]!.add(item);
        addedCount++;
      }
    }

    // 3. 실제 추가된 항목이 있을 때 폴더 빨간 점도 함께 켭니다.
    if (addedCount > 0) {
      _notices[alias] = NoticeChronology.sortedNewestFirst(_notices[alias]!);
      _siteMetadata[alias]?['has_new'] = true;
      notifyListeners();
      _saveToLocal();
    }
  }

  // NoticeProvider.dart 내부에 추가
  Future<String> registerNewSite(
    String url,
    String alias, {
    void Function(int siteId)? onSiteAccepted,
  }) async {
    try {
      final String? token = await storage.read(key: "jwt_token");

      if (token == null) {
        return "NEED_LOGIN"; // 로그인 필요
      }

      final response = await http
          .post(
            Uri.parse('https://${_ipAddress}/v1/add-site'),
            headers: {
              'Content-Type': 'application/json',
              'Authorization': 'Bearer $token',
            },
            body: jsonEncode({'url': url, 'alias': alias}),
          )
          .timeout(const Duration(seconds: 120));

      if (response.statusCode == 401) return "NEED_LOGIN";

      final dynamic decodedBody = jsonDecode(response.body);
      if (decodedBody is! Map<String, dynamic>) {
        return "INVALID_SERVER_RESPONSE";
      }

      if (response.statusCode != 200) {
        final dynamic detail = decodedBody['detail'];
        final String errorCode = detail is String
            ? detail
            : response.statusCode == 422
            ? "INVALID_REQUEST"
            : "INVALID_SERVER_RESPONSE";
        debugPrint("❌ 서버 응답 에러 (상태코드 ${response.statusCode}): $errorCode");
        return errorCode;
      }

      if (decodedBody['status'] != 'success') {
        return "INVALID_SERVER_RESPONSE";
      }

      final int? siteId = _parseSiteId(decodedBody['site_id']);
      if (siteId == null) return "INVALID_SERVER_RESPONSE";
      onSiteAccepted?.call(siteId);

      await PreferencesService.saveAlias(url, alias);
      await fetchNoticesFromServer();

      final bool registrationCompleted =
          decodedBody['registration_completed'] == true;
      final String registrationState =
          decodedBody['message']?.toString().toUpperCase() ?? '';

      debugPrint(
        "✅ 사이트 등록 요청 접수. Site ID: $siteId, "
        "State: $registrationState",
      );

      if (registrationCompleted || registrationState == 'ACTIVE') {
        return "SUCCESS";
      }
      if (registrationState == 'PENDING') {
        return "PENDING";
      }
      return "INVALID_SERVER_RESPONSE";
    } on TimeoutException {
      return "TIMEOUT_ERROR";
    } on http.ClientException {
      return "NETWORK_ERROR";
    } on FormatException {
      return "INVALID_SERVER_RESPONSE";
    } catch (e) {
      debugPrint("❌ 사이트 등록 실패: $e");
      return "UNKNOWN_ERROR";
    }
  }

  static int? _parseId(dynamic value) {
    if (value is int) return value;
    if (value is num) return value.toInt();
    return int.tryParse(value?.toString() ?? '');
  }

  int? _parseSiteId(dynamic value) => _parseId(value);

  /// 최초 수집이 성공하거나 실패할 때까지 사이트 상태를 확인합니다.
  ///
  /// 통신 timeout과 일시적인 네트워크 오류는 수집 실패가 아니므로
  /// polling을 계속합니다. 화면이 폐기되면 [shouldContinue]로 종료합니다.
  Future<String> waitForSiteRegistration(
    int siteId, {
    Duration pollInterval = const Duration(seconds: 3),
    bool Function()? shouldContinue,
  }) async {
    while (shouldContinue?.call() ?? true) {
      try {
        final String? token = await storage.read(key: "jwt_token");
        if (token == null) return "NEED_LOGIN";

        final response = await http
            .get(
              Uri.parse('https://${_ipAddress}/v1/sites/$siteId/status'),
              headers: {
                'Authorization': 'Bearer $token',
                'Content-Type': 'application/json',
              },
            )
            .timeout(const Duration(seconds: 15));

        if (response.statusCode == 401) return "NEED_LOGIN";

        if (response.statusCode == 200) {
          final dynamic decodedBody = jsonDecode(response.body);
          if (decodedBody is! Map<String, dynamic> ||
              decodedBody['site'] is! Map) {
            return "INVALID_SERVER_RESPONSE";
          }

          final Map<String, dynamic> site = Map<String, dynamic>.from(
            decodedBody['site'] as Map,
          );
          final bool registrationCompleted =
              site['registration_completed'] == true;
          final String crawlStatus =
              site['crawl_status']?.toString().toLowerCase() ?? 'unknown';

          if (registrationCompleted || crawlStatus == 'active') {
            await fetchNoticesFromServer();
            return "SUCCESS";
          }

          if (crawlStatus == 'failed' || crawlStatus == 'blocked') {
            await fetchNoticesFromServer();
            final String? errorCode = site['error_code']?.toString().trim();
            if (errorCode != null && errorCode.isNotEmpty) return errorCode;
            return crawlStatus == 'blocked'
                ? "SITE_ACCESS_BLOCKED"
                : "SITE_REGISTRATION_FAILED";
          }
        } else if (response.statusCode == 404) {
          return "SITE_NOT_FOUND";
        }
      } on TimeoutException {
        debugPrint("⚠️ Site $siteId 상태 조회 timeout. 재시도합니다.");
      } on http.ClientException catch (e) {
        debugPrint("⚠️ Site $siteId 상태 조회 네트워크 오류: $e");
      } on FormatException {
        return "INVALID_SERVER_RESPONSE";
      } catch (e) {
        debugPrint("⚠️ Site $siteId 상태 조회 실패: $e");
      }

      if (!(shouldContinue?.call() ?? true)) break;
      await Future<void>.delayed(pollInterval);
    }

    return "CANCELLED";
  }

  // --- 1. 개별 공지 삭제 함수 ---
  Future<void> deleteIndividualNotice(
    String siteName,
    int noticeId,
    String userToken,
  ) async {
    // 1. 로컬 환경의 FastAPI 서버 주소 (안드로이드 에뮬레이터 기준 10.0.2.2 사용)
    // 실제 서비스 시에는 환경 변수(dotenv 등)로 관리하는 것이 좋습니다.
    final url = Uri.parse('https://${_ipAddress}/v1/notices/$noticeId');

    try {
      // 2. 서버로 DELETE 요청 전송 (JWT 토큰 포함)
      final response = await http.delete(
        url,
        headers: {
          'Authorization':
              'Bearer $userToken', // Depends(get_current_user_id) 통과를 위해 필요
        },
      );

      // 3. 서버 통신 성공(200 OK) 시에만 로컬 UI 업데이트 수행
      if (response.statusCode == 200) {
        if (_notices.containsKey(siteName)) {
          _notices[siteName]!.removeWhere(
            (notice) => notice['notice_id'] == noticeId,
          );
          notifyListeners();
          _saveToLocal();
          debugPrint("✅ 백엔드 및 로컬 항목 삭제 완료: $noticeId");
        }
      } else {
        // 400, 500 등 서버 에러 발생 시 처리
        debugPrint("❌ 서버 삭제 실패: 상태 코드 ${response.statusCode}");
        // TODO: 사용자에게 "삭제에 실패했습니다"라는 SnackBar 또는 Dialog 띄우기
      }
    } catch (e) {
      // 네트워크 단절 등 예외 상황 처리
      debugPrint("❌ 네트워크 API 통신 오류 발생: $e");
    }
  }

  // --- 2. 구독 탭 폴더 순서 변경 ---
  Future<void> reorderSubscriptions(int oldIndex, int newIndex) async {
    if (oldIndex < newIndex) {
      newIndex -= 1;
    }

    // 1. 현재 키(사이트 별명/이름) 순서를 리스트로 추출 [cite: 2026-02-15]
    List<String> keys = _notices.keys.toList();

    // 2. 리스트 내 순서 변경 [cite: 2026-02-15]
    final String movedKey = keys.removeAt(oldIndex);
    keys.insert(newIndex, movedKey);

    // 3. 변경된 순서대로 새로운 Map 재구성 (순서 보존 핵심) [cite: 2026-02-15]
    Map<String, List<Map<String, dynamic>>> reorderedMap = {};
    for (var key in keys) {
      reorderedMap[key] = _notices[key]!;
    }

    // 4. 전체 데이터 교체 및 알림 [cite: 2026-02-15]
    _notices = reorderedMap;
    notifyListeners();
    await _saveCurrentSubscriptionOrder();
    await _saveToLocal();
  }

  Future<List<int>> _ensureSubscriptionOrderLoaded() {
    if (_isSubscriptionOrderLoaded) {
      return Future.value(_subscriptionOrder);
    }

    final runningLoad = _subscriptionOrderLoadInFlight;
    if (runningLoad != null) return runningLoad;

    final load = PreferencesService.loadSubscriptionOrder().then((order) {
      _subscriptionOrder = order;
      _isSubscriptionOrderLoaded = true;
      return order;
    });
    _subscriptionOrderLoadInFlight = load;
    return load.whenComplete(() {
      if (identical(_subscriptionOrderLoadInFlight, load)) {
        _subscriptionOrderLoadInFlight = null;
      }
    });
  }

  Map<String, List<Map<String, dynamic>>> _applySubscriptionOrder(
    Map<String, List<Map<String, dynamic>>> source,
    Map<String, Map<String, dynamic>> metadata,
  ) {
    if (_subscriptionOrder.isEmpty || source.length < 2) {
      return Map<String, List<Map<String, dynamic>>>.from(source);
    }

    final remaining = Map<String, List<Map<String, dynamic>>>.from(source);
    final ordered = <String, List<Map<String, dynamic>>>{};

    for (final siteId in _subscriptionOrder) {
      String? matchingAlias;
      for (final alias in remaining.keys) {
        if (_siteIdForAlias(alias, remaining, metadata) == siteId) {
          matchingAlias = alias;
          break;
        }
      }
      if (matchingAlias != null) {
        ordered[matchingAlias] = remaining.remove(matchingAlias)!;
      }
    }

    ordered.addAll(remaining);
    return ordered;
  }

  Map<String, List<Map<String, dynamic>>> _sortNoticeGroups(
    Map<String, List<Map<String, dynamic>>> source,
  ) {
    return source.map(
      (siteName, notices) =>
          MapEntry(siteName, NoticeChronology.sortedNewestFirst(notices)),
    );
  }

  int? _siteIdForAlias(
    String alias,
    Map<String, List<Map<String, dynamic>>> notices,
    Map<String, Map<String, dynamic>> metadata,
  ) {
    final metadataId = _parseSiteId(metadata[alias]?['site_id']);
    if (metadataId != null) return metadataId;

    for (final notice in notices[alias] ?? const <Map<String, dynamic>>[]) {
      final noticeSiteId = _parseSiteId(notice['site_id']);
      if (noticeSiteId != null) return noticeSiteId;
    }
    return null;
  }

  Future<void> _saveCurrentSubscriptionOrder() async {
    final order = <int>[];
    for (final alias in _notices.keys) {
      final siteId = _siteIdForAlias(alias, _notices, _siteMetadata);
      if (siteId != null && !order.contains(siteId)) order.add(siteId);
    }
    _subscriptionOrder = order;
    _isSubscriptionOrderLoaded = true;
    await PreferencesService.saveSubscriptionOrder(order);
  }

  // --- 3. 구독 탭 폴더 삭제 함수 (서버 연동 및 낙관적 업데이트 적용) ---
  Future<bool> deleteSubscription(String targetAlias) async {
    // 1. 서버 통신에 필요한 식별자(site_id) 및 인증 토큰 획득
    final String? token = await PreferencesService.getAuthToken();

    if (token == null || token.isEmpty) {
      debugPrint("❌ 로그인 토큰이 없어 구독 삭제를 중단합니다.");
      return false;
    }

    int? siteId = getSiteId(targetAlias);
    if (siteId == null) {
      await _refreshSubscriptionMetadata(token);
      siteId = getSiteId(targetAlias);
    }
    if (siteId == null) {
      debugPrint("❌ '$targetAlias'의 siteId를 찾을 수 없어 구독 삭제를 중단합니다.");
      return false;
    }

    // 2. 로컬 저장소(SharedPreferences) 키 찾기 (기존 로직 유지)
    final prefs = await SharedPreferences.getInstance();
    final allKeys = prefs.getKeys();
    String? targetUrl;
    final cleanTargetAlias = targetAlias.trim();

    for (String key in allKeys) {
      final storedValue = prefs.getString(key);
      if (storedValue != null && storedValue.trim() == cleanTargetAlias) {
        targetUrl = key;
        break;
      }
    }

    // 3. 낙관적 업데이트를 위한 데이터 백업
    final bool backupHasKey = _notices.containsKey(targetAlias);
    final List<Map<String, dynamic>>? backupNotices = _notices[targetAlias];
    final Map<String, dynamic>? backupMetadata = _siteMetadata[targetAlias];
    final Map<String, dynamic>? backupDisplayLimit =
        _displayLimits[targetAlias];

    // 4. UI 즉시 반영: 서버 응답을 기다리지 않고 메모리에서 먼저 삭제하여 체감 속도 향상
    if (backupHasKey || backupMetadata != null) {
      _notices.remove(targetAlias);
      _siteMetadata.remove(targetAlias); // 메타데이터도 찌꺼기가 남지 않게 함께 지워줍니다.
      _newBadgeHighlights.remove(targetAlias);
      _displayLimits.remove(targetAlias);
      notifyListeners();
    }

    try {
      // 5. 실제 서버(DB)에 삭제 요청 전송
      // 💡 [데이터 부족 안내] 삭제를 위한 정확한 API 엔드포인트는 백엔드 구현에 따라 다를 수 있습니다.
      // RESTful 표준 및 기존 코드를 참고하여 임의로 '/subscriptions/$siteId' 로 작성했습니다.
      final response = await http.delete(
        Uri.parse('https://${_ipAddress}/v1/subscriptions/$siteId'),
        headers: {
          'Authorization': 'Bearer $token',
          'Content-Type': 'application/json',
        },
      );

      // 6. 서버 응답 확인
      if (response.statusCode == 200 || response.statusCode == 204) {
        // 서버 DB에서 성공적으로 삭제된 것이 확인되면, 기기의 SharedPreferences에서도 영구 삭제
        if (targetUrl != null) {
          await prefs.remove(targetUrl);
        }
        await PreferencesService.saveDisplayLimits(_displayLimits);
        await _saveToLocal(); // 로컬 파일 갱신
        debugPrint("✅ 서버 및 로컬에서 '$targetAlias' 구독 삭제 완료");
        return true;
      } else {
        // HTTP 상태 코드가 실패를 가리키면 예외를 발생시킴
        throw Exception('서버 측 삭제 실패 (상태 코드: ${response.statusCode})');
      }
    } catch (e) {
      debugPrint("⚠️ 통신 에러 또는 서버 삭제 실패: $e");

      // 7. 에러 발생 시 롤백 (원상복구)
      // 네트워크 연결이 끊겼거나 서버 에러 시, 화면에서 지웠던 데이터를 다시 복구시켜 데이터 유실 방지
      if (backupHasKey && backupNotices != null) {
        _notices[targetAlias] = backupNotices;
      }
      if (backupMetadata != null) {
        _siteMetadata[targetAlias] = backupMetadata;
      }
      if (backupDisplayLimit != null) {
        _displayLimits[targetAlias] = backupDisplayLimit;
      }
      if (backupHasKey || backupMetadata != null) {
        notifyListeners();
        debugPrint("🔄 서버 통신 실패로 인해 '$targetAlias' UI 상태를 롤백했습니다.");
      }
      return false;
    }
  }

  Future<void> _refreshSubscriptionMetadata(String token) async {
    try {
      final response = await http.get(
        Uri.parse('https://${_ipAddress}/v1/subscriptions_sites'),
        headers: {
          'Authorization': 'Bearer $token',
          'Content-Type': 'application/json',
        },
      );
      if (response.statusCode != 200) return;

      final dynamic decoded = jsonDecode(response.body);
      if (decoded is! Map || decoded['sites'] is! List) return;

      final Map<String, Map<String, dynamic>> refreshed = {};
      for (final dynamic rawSite in decoded['sites'] as List) {
        if (rawSite is! Map) continue;
        final Map<String, dynamic> site = Map<String, dynamic>.from(rawSite);
        final String alias =
            site['alias']?.toString() ?? site['url']?.toString() ?? '';
        final int? siteId = _parseSiteId(site['site_id']);
        if (alias.isEmpty || siteId == null) continue;
        refreshed[alias] = {
          'site_id': siteId,
          'has_new': site['has_new'] == true,
          'notification_enabled': site['notification_enabled'] == true,
        };
      }

      _siteMetadata = refreshed;
      notifyListeners();
      await PreferencesService.saveSiteMetadata(_siteMetadata);
    } catch (e) {
      debugPrint("⚠️ 구독 식별자 갱신 실패: $e");
    }
  }

  // NoticeProvider.dart 내부에 추가할 로직
  // 읽음 처리 함수 수정 [cite: 2026-02-17]
  Future<void> markAsRead(String siteName) async {
    // 다시 String으로 변경
    // 1. 이미 저장된 메타데이터에서 siteId를 찾습니다. [cite: 2026-02-17]
    // _siteMetadata는 서버에서 사이트 목록을 가져올 때 site_id를 저장하고 있어야 합니다.
    final int? siteId = getSiteId(siteName);

    if (siteId == null) {
      debugPrint("❌ $siteName에 해당하는 siteId를 찾을 수 없습니다.");
      return;
    }

    // 비동기 토큰/HTTP 작업보다 먼저 현재 신규 상태를 스냅샷합니다.
    // 그래야 사용자가 폴더를 빠르게 닫았을 때 highlight가 되살아나지 않습니다.
    final bool previousHasNew = _siteMetadata[siteName]?['has_new'] == true;
    final List<Map<String, dynamic>> notices = _notices[siteName] ?? [];
    final Set<int> previouslyNewNoticeIds = notices
        .where(isNoticeNew)
        .map((notice) => _parseId(notice['notice_id']))
        .whereType<int>()
        .toSet();

    // 빈 Set도 현재 폴더가 열린 동안의 신규 표시 세션을 뜻합니다.
    // 상태 응답 뒤 공지 응답이 늦게 도착해도 카드 ID를 이 Set에 합칠 수 있습니다.
    if (previousHasNew || previouslyNewNoticeIds.isNotEmpty) {
      _newBadgeHighlights[siteName] = previouslyNewNoticeIds;
    }
    _siteMetadata[siteName]?['has_new'] = false;
    for (final notice in notices) {
      notice['is_new'] = false;
    }
    notifyListeners();

    void restoreUnreadState() {
      _newBadgeHighlights.remove(siteName);
      _siteMetadata[siteName]?['has_new'] = previousHasNew;
      for (final notice in notices) {
        if (previouslyNewNoticeIds.contains(_parseId(notice['notice_id']))) {
          notice['is_new'] = true;
        }
      }
      notifyListeners();
    }

    // 읽음 처리와 동시에 진행 중이던 새로고침은 읽기 전 응답을 뒤늦게
    // 덮어쓸 수 있으므로, 성공 후 해당 요청까지 합쳐서 정리합니다.
    final Future<void>? fetchToReconcile = _fetchInFlight;

    // 2. 보안을 위해 저장된 JWT 토큰을 가져옵니다.
    final String? token = await storage.read(key: "jwt_token");

    if (token == null) {
      restoreUnreadState();
      debugPrint("로그인 토큰이 없습니다.");
      return;
    }

    // 3. 추출한 siteId를 사용하여 API를 호출합니다.
    try {
      final response = await http.patch(
        Uri.parse('https://${_ipAddress}/v1/sites/$siteId/view'),
        headers: {
          'Authorization': 'Bearer $token',
          'Content-Type': 'application/json',
        },
      );

      if (response.statusCode == 200) {
        if (fetchToReconcile != null) {
          await fetchToReconcile;
        }

        // 읽음 요청과 새로고침이 겹쳤다면 늦게 끝난 새로고침이 과거의
        // has_new/is_new를 다시 쓸 수 있으므로 성공 시 한 번 더 정리합니다.
        final latestNotices = _notices[siteName] ?? [];
        final latestNewNoticeIds = latestNotices
            .where(isNoticeNew)
            .map((notice) => _parseId(notice['notice_id']))
            .whereType<int>()
            .toSet();
        final activeHighlights = _newBadgeHighlights[siteName];
        if (activeHighlights != null) {
          activeHighlights.addAll(latestNewNoticeIds);
        }
        _siteMetadata[siteName]?['has_new'] = false;
        for (final notice in latestNotices) {
          notice['is_new'] = false;
        }
        notifyListeners();
        await _saveToLocal();
        debugPrint("✅ Site $siteId ($siteName) 읽음 처리 완료");
      } else {
        throw Exception('읽음 처리 실패: ${response.statusCode}');
      }
    } catch (e) {
      restoreUnreadState();
      debugPrint("❌ 읽음 처리 API 호출 에러: $e");
    }
  }
}
