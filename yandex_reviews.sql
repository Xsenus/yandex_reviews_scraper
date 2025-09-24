-- yandex_reviews.sql
CREATE TABLE IF NOT EXISTS yandex_reviews (
    id BIGSERIAL PRIMARY KEY,
    source_url TEXT NOT NULL,
    user_name TEXT,
    rating INTEGER,
    review_text TEXT,
    review_date TIMESTAMPTZ,
    raw JSONB,
    fingerprint TEXT GENERATED ALWAYS AS (
        md5(
            coalesce(user_name,'') || '|' ||
            coalesce(review_text,'') || '|' ||
            coalesce(to_char(review_date,'YYYY-MM-DD"T"HH24:MI:SSOF'),'')
        )
    ) STORED,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Уникальность по содержанию (чтобы не плодить дубли при повторных прогонах)
CREATE UNIQUE INDEX IF NOT EXISTS ux_yandex_reviews_fingerprint
    ON yandex_reviews(fingerprint);
