-- WTS Bot - Run once in Supabase SQL Editor

CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  username text UNIQUE NOT NULL,
  password_hash text NOT NULL,
  balance float DEFAULT 0,
  created_at timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS numbers (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid REFERENCES users(id),
  whatsapp_number text UNIQUE NOT NULL,
  account_type text,
  daily_limit int DEFAULT 1,
  status text DEFAULT 'pending',
  is_removed boolean DEFAULT false,
  added_at timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tasks (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  number_id uuid REFERENCES numbers(id),
  user_id uuid REFERENCES users(id),
  earnings_usd float,
  raw_message text,
  completed_at timestamptz DEFAULT now(),
  UNIQUE(number_id, completed_at)
);
