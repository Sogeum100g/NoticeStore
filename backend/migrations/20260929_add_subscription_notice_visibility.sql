BEGIN;

CREATE TABLE IF NOT EXISTS subscription_visible_notices (
    subscription_id INTEGER NOT NULL,
    notice_id INTEGER NOT NULL,
    visible_since TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_subscription_visible_notices
        PRIMARY KEY (subscription_id, notice_id),
    CONSTRAINT fk_subscription_visible_notices_subscription
        FOREIGN KEY (subscription_id)
        REFERENCES user_subscriptions(subscription_id) ON DELETE CASCADE,
    CONSTRAINT fk_subscription_visible_notices_notice
        FOREIGN KEY (notice_id) REFERENCES notices(notice_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_subscription_visible_notices_notice_id
    ON subscription_visible_notices (notice_id);

-- Preserve the feed that existing users already had before visibility became
-- subscription-specific. New subscriptions are populated from their first
-- successful post-registration crawl instead.
INSERT INTO subscription_visible_notices (subscription_id, notice_id)
SELECT us.subscription_id, n.notice_id
FROM user_subscriptions us
JOIN notices n ON n.site_id = us.site_id
WHERE us.registration_completed_at IS NOT NULL
  AND n.is_active = TRUE
ON CONFLICT (subscription_id, notice_id) DO NOTHING;

COMMIT;
