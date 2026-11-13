// lib/models/app_settings_model.dart

class AppSettingsModel {
  final bool isNotificationEnabled;
  final bool isDarkMode;
  final String appVersion;
  final List<String> globalKeywords;

  AppSettingsModel({
    required this.isNotificationEnabled,
    required this.isDarkMode,
    required this.appVersion,
    required this.globalKeywords,
  });

  // 저장값이 없는 경우 전체 알림은 안전하게 OFF로 시작합니다.
  factory AppSettingsModel.fromJson(Map<String, dynamic> json) {
    return AppSettingsModel(
      isNotificationEnabled: json['is_notification_enabled'] ?? false,
      isDarkMode: json['is_dark_mode'] ?? false,
      appVersion: json['app_version'] ?? "1.0.0",
      globalKeywords: List<String>.from(json['global_keywords'] ?? []),
    );
  }

  Map<String, dynamic> toJson() => {
    'is_notification_enabled': isNotificationEnabled,
    'is_dark_mode': isDarkMode,
    'app_version': appVersion,
    'global_keywords': globalKeywords,
  };

  // 💡 [불변성 유지] 필드 확장 [cite: 2025-10-01]
  AppSettingsModel copyWith({
    bool? isNotificationEnabled,
    bool? isDarkMode,
    String? appVersion,
    List<String>? globalKeywords,
  }) {
    return AppSettingsModel(
      isNotificationEnabled:
          isNotificationEnabled ?? this.isNotificationEnabled,
      isDarkMode: isDarkMode ?? this.isDarkMode,
      appVersion: appVersion ?? this.appVersion,
      globalKeywords: globalKeywords ?? this.globalKeywords,
    );
  }
}
