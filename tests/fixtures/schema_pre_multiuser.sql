CREATE TABLE api_keys (
	id INTEGER NOT NULL, 
	name VARCHAR NOT NULL, 
	key_hash VARCHAR NOT NULL, 
	key_prefix VARCHAR NOT NULL, 
	created_at DATETIME, 
	last_used_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE auth_sessions (
	id INTEGER NOT NULL, 
	token VARCHAR NOT NULL, 
	created_at DATETIME, 
	expires_at DATETIME NOT NULL, 
	last_used_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE episodes (
	id INTEGER NOT NULL, 
	feed_id INTEGER NOT NULL, 
	title VARCHAR, 
	guid VARCHAR NOT NULL, 
	enclosure_url VARCHAR, 
	enclosure_type VARCHAR, 
	enclosure_length BIGINT, 
	published_at DATETIME, 
	date_is_approximate BOOLEAN NOT NULL, 
	description TEXT, 
	duration VARCHAR, 
	episode_number INTEGER, 
	season_number INTEGER, 
	episode_image_url VARCHAR, 
	author VARCHAR, 
	link VARCHAR, 
	status VARCHAR NOT NULL, 
	file_path VARCHAR, 
	file_size BIGINT, 
	download_progress INTEGER, 
	download_date DATETIME, 
	queued_at DATETIME, 
	error_message TEXT, 
	custom_image_url VARCHAR, 
	hidden BOOLEAN, 
	seq_number INTEGER, 
	seq_number_locked BOOLEAN, 
	filename_outdated BOOLEAN, 
	custom_id3_tags JSON, 
	id3_tags_outdated BOOLEAN, 
	imported BOOLEAN, 
	played BOOLEAN, 
	play_position_seconds INTEGER, 
	last_played_at DATETIME, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(feed_id) REFERENCES feeds (id) ON DELETE CASCADE
);
CREATE TABLE feeds (
	id INTEGER NOT NULL, 
	title VARCHAR, 
	url VARCHAR NOT NULL, 
	description TEXT, 
	image_url VARCHAR, 
	website_url VARCHAR, 
	author VARCHAR, 
	language VARCHAR, 
	category VARCHAR, 
	download_path VARCHAR, 
	check_interval INTEGER, 
	filename_date_prefix BOOLEAN, 
	filename_episode_number BOOLEAN, 
	organize_by_year BOOLEAN, 
	save_xml BOOLEAN, 
	id3_enabled BOOLEAN, 
	id3_field_mapping JSON, 
	podcast_group VARCHAR, 
	primary_feed_id INTEGER, 
	auto_download_new BOOLEAN, 
	episode_number_start INTEGER NOT NULL, 
	initial_sync_complete BOOLEAN, 
	download_all_on_first_sync BOOLEAN, 
	custom_image_url VARCHAR, 
	keep_latest INTEGER, 
	keep_unplayed BOOLEAN, 
	autoclean_enabled BOOLEAN, 
	autoclean_mode VARCHAR, 
	autoclean_exclude BOOLEAN, 
	play_order VARCHAR, 
	active BOOLEAN, 
	last_checked DATETIME, 
	last_error TEXT, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (url), 
	FOREIGN KEY(primary_feed_id) REFERENCES feeds (id)
);
CREATE TABLE global_settings (
	id INTEGER NOT NULL, 
	download_path VARCHAR, 
	check_interval INTEGER, 
	filename_date_prefix BOOLEAN, 
	filename_episode_number BOOLEAN, 
	organize_by_year BOOLEAN, 
	save_xml BOOLEAN, 
	max_concurrent_downloads INTEGER, 
	auto_download_new BOOLEAN, 
	default_id3_mapping JSON, 
	log_max_entries INTEGER, 
	episode_page_size INTEGER, 
	keep_latest INTEGER, 
	keep_unplayed BOOLEAN, 
	auto_played_threshold INTEGER, 
	theme VARCHAR, 
	show_suggested_listening BOOLEAN, 
	default_play_order VARCHAR, 
	setup_complete BOOLEAN, 
	auth_enabled BOOLEAN, 
	auth_username VARCHAR, 
	auth_password_hash VARCHAR, 
	timezone VARCHAR, 
	scheduled_xml_enabled BOOLEAN, 
	scheduled_xml_time VARCHAR, 
	scheduled_opml_enabled BOOLEAN, 
	scheduled_opml_time VARCHAR, 
	scheduled_sync_enabled BOOLEAN, 
	scheduled_sync_time VARCHAR, 
	download_window_enabled BOOLEAN, 
	download_window_start VARCHAR, 
	download_window_end VARCHAR, 
	autoclean_enabled BOOLEAN, 
	autoclean_mode VARCHAR, 
	autoclean_time VARCHAR, 
	sync_lookback_limit INTEGER, 
	api_enabled BOOLEAN, 
	notify_enabled BOOLEAN, 
	notify_kind VARCHAR, 
	notify_url VARCHAR, 
	notify_token VARCHAR, 
	public_url VARCHAR, 
	PRIMARY KEY (id)
);
CREATE TABLE player_state (
	id INTEGER NOT NULL, 
	current_episode_id INTEGER, 
	context_type VARCHAR, 
	context_id INTEGER, 
	context_filter VARCHAR, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(current_episode_id) REFERENCES episodes (id) ON DELETE SET NULL
);
CREATE TABLE playlist_episodes (
	id INTEGER NOT NULL, 
	playlist_id INTEGER NOT NULL, 
	episode_id INTEGER NOT NULL, 
	position INTEGER NOT NULL, 
	added_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(playlist_id) REFERENCES playlists (id) ON DELETE CASCADE, 
	FOREIGN KEY(episode_id) REFERENCES episodes (id) ON DELETE CASCADE
);
CREATE TABLE playlists (
	id INTEGER NOT NULL, 
	name VARCHAR NOT NULL, 
	description TEXT, 
	type VARCHAR NOT NULL, 
	feed_id INTEGER, 
	filter VARCHAR, 
	rules TEXT, 
	is_system BOOLEAN, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(feed_id) REFERENCES feeds (id) ON DELETE CASCADE
);
CREATE INDEX ix_api_keys_id ON api_keys (id);
CREATE UNIQUE INDEX ix_api_keys_key_hash ON api_keys (key_hash);
CREATE INDEX ix_auth_sessions_id ON auth_sessions (id);
CREATE UNIQUE INDEX ix_auth_sessions_token ON auth_sessions (token);
CREATE INDEX ix_episodes_feed_window ON episodes (feed_id, published_at, id, hidden, status, played);
CREATE INDEX ix_episodes_hidden ON episodes (hidden);
CREATE INDEX ix_episodes_id ON episodes (id);
CREATE INDEX ix_episodes_played ON episodes (played);
CREATE INDEX ix_episodes_status ON episodes (status);
CREATE INDEX ix_episodes_status_download ON episodes (status, download_date);
CREATE INDEX ix_feeds_id ON feeds (id);
CREATE INDEX ix_feeds_primary_feed_id ON feeds (primary_feed_id);
CREATE INDEX ix_global_settings_id ON global_settings (id);
CREATE INDEX ix_playlist_episodes_episode  ON playlist_episodes (episode_id);
CREATE INDEX ix_playlist_episodes_id ON playlist_episodes (id);
CREATE INDEX ix_playlist_episodes_playlist ON playlist_episodes (playlist_id, position);
CREATE INDEX ix_playlists_id ON playlists (id);
