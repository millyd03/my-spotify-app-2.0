"""Playlist generation using Gemini AI."""
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional
from datetime import datetime
from zoneinfo import ZoneInfo
from database import Playlist
from models import PlaylistCreateResponse
from database import Ruleset
from rulesets.matcher import apply_ruleset_filters, get_date_filters
from datetime import datetime
from sqlalchemy import delete
from definition.day_intros import DayIntros
from definition.artist_tiers import ArtistTiers


async def generate_playlist(
    db: AsyncSession,
    user_id: int,
    num_songs: int,
    is_daily_drive: bool,
    allow_explicit: bool,
    ruleset: Optional[Ruleset],
    guidelines: Optional[str],
    music_only: bool,
    timezone: Optional[str],
    spotify_client
) -> PlaylistCreateResponse:
    """Generate a playlist using Gemini AI or source playlists."""
    # Ensure guidelines is a string
    guidelines = guidelines or ""
    
    # Check for source playlists
    source_playlist_names = []
    has_replace_mode = False
    if ruleset and hasattr(ruleset, 'source_playlist_names') and ruleset.source_playlist_names:
        source_playlist_names.extend(ruleset.source_playlist_names)
    if ruleset and hasattr(ruleset, 'source_mode') and ruleset.source_mode == 'replace':
        has_replace_mode = True
    
    source_tracks = []
    if source_playlist_names:
        # Get user's playlists to find IDs by name
        user_playlists = await spotify_client.get_user_playlists()
        playlist_name_to_id = {p['name']: p['id'] for p in user_playlists}
        
        for name in source_playlist_names:
            if name in playlist_name_to_id:
                tracks = await spotify_client.get_playlist_tracks(playlist_name_to_id[name])
                source_tracks.extend(tracks)
        
        # Remove duplicates by URI
        seen_uris = set()
        unique_source_tracks = []
        for track in source_tracks:
            uri = track.get('uri')
            if uri and uri not in seen_uris:
                seen_uris.add(uri)
                unique_source_tracks.append(track)
        source_tracks = unique_source_tracks
        
        # Apply ruleset filters
        if ruleset:
            source_tracks = apply_ruleset_filters(source_tracks, ruleset)
    
    # If we have source tracks and replace mode, use them directly
    if source_tracks and has_replace_mode:
        found_tracks = [track['id'] for track in source_tracks]
        found_episodes = []  # Source playlists are music-only for now
        playlist_name = f"{guidelines} ({ruleset.name if ruleset else 'Ruleset'})"
        playlist_description = f"Generated from ruleset: {ruleset.name if ruleset else 'Unknown'}"
    else:
        # Proceed with AI generation
        # Get user's followed artists (fallback to top artists if permission not granted)
        followed_artists = []
        try:
            followed_artists = await spotify_client.get_followed_artists()  # Fetch all
        except Exception as e:
            print(f"Warning: Could not fetch followed artists ({e}), falling back to top artists")
            followed_artists = await spotify_client.get_top_artists(limit=50, time_range="long_term")
        
        # Get followers for tier determination
        artist_tiers = {}
        for artist in followed_artists:
            try:
                artist_details = await spotify_client.get_artist(artist['id'])
                followers = artist_details.get('followers', {}).get('total', 0)
                if followers >= ArtistTiers.TIER_5.value:
                    tier = 5
                elif followers >= ArtistTiers.TIER_4.value:
                    tier = 4
                elif followers >= ArtistTiers.TIER_3.value:
                    tier = 3
                elif followers >= ArtistTiers.TIER_2.value:
                    tier = 2
                else:
                    tier = 1
                artist_tiers[artist['id']] = tier
            except Exception:
                artist_tiers[artist['id']] = 1  # default to lowest tier
        
        # Get user's saved podcasts (if not music_only)
        podcasts = []
        if not music_only:
            podcasts = await spotify_client.get_saved_podcasts()
        
        # Get user's saved tracks for reference
        saved_tracks = await spotify_client.get_user_saved_tracks(limit=100)
        
        # Build context for Gemini
        artists_info = "\n".join([f"- {artist['name']}" for artist in followed_artists[:30]])
        podcasts_info = "\n".join([f"- {podcast['name']}" for podcast in podcasts[:20]]) if podcasts else "None"
        
        # Build ruleset constraints
        ruleset_constraints = []
        if ruleset:
            date_filters = get_date_filters(ruleset)
            constraint_parts = []
            
            if date_filters["max_year"] is not None:
                constraint_parts.append(f"all songs must be from {date_filters['max_year']} or earlier")
            if date_filters["min_year"] is not None:
                constraint_parts.append(f"all songs must be from {date_filters['min_year']} or later")
            
            if "genre_filter" in ruleset.criteria:
                genres = ruleset.criteria["genre_filter"]
                if isinstance(genres, list):
                    constraint_parts.append(f"only include genres: {', '.join(genres)}")
            
            if constraint_parts:
                ruleset_constraints.append(f"- {ruleset.name}: " + "; ".join(constraint_parts))
            else:
                ruleset_constraints.append(f"- {ruleset.name}: follow the ruleset criteria")
        
        ruleset_text = "\n".join(ruleset_constraints) if ruleset_constraints else "None"
        
        # If we have source tracks, mention them in prompt
        source_info = ""
        if source_tracks:
            source_info = f"\nAvailable source tracks from playlists ({len(source_tracks)} tracks): prioritize using these tracks when possible."
        
        # Generate playlist from followed artists using tier-based selection
        import random
        
        found_tracks = []
        found_episodes = []  # Skip episodes for now
        
        if followed_artists:
            # Initialize song count per artist to enforce tier-based limits
            artist_song_count = {artist['id']: 0 for artist in followed_artists}
            
            while len(found_tracks) < num_songs:
                # Get eligible artists who haven't reached their tier limit
                eligible_artists = [
                    artist for artist in followed_artists
                    if artist_song_count[artist['id']] < artist_tiers.get(artist['id'], 1)
                ]
                
                if not eligible_artists:
                    break  # No more artists available
                
                # Weights based on tier for eligible artists
                weights = [artist_tiers.get(artist['id'], 1) for artist in eligible_artists]
                selected_artist = random.choices(eligible_artists, weights=weights, k=1)[0]
                
                # Get top tracks for the selected artist
                top_tracks = await spotify_client.get_artist_top_tracks(selected_artist['id'])
                if not top_tracks:
                    continue  # Skip if no tracks available
                
                available_tracks = top_tracks.copy()
                
                # Select a random track with explicit filtering (up to 5 retries)
                track = None
                if available_tracks:
                    track = random.choice(available_tracks)
                    available_tracks.remove(track)
                    
                    if not allow_explicit and track.get('explicit', False):
                        retry_count = 0
                        while retry_count < 5 and available_tracks:
                            track = random.choice(available_tracks)
                            available_tracks.remove(track)
                            if not track.get('explicit', False):
                                break
                            retry_count += 1
                        # Use the track if found, or the last selected if retries exhausted
                
                if track:
                    found_tracks.append(track['id'])
                    artist_song_count[selected_artist['id']] += 1
        
        playlist_name = guidelines if guidelines else "Generated Playlist"
        playlist_description = f"Playlist with {num_songs} songs from followed artists"
        
        # Apply ruleset filters to found tracks
        if ruleset:
            track_details = []
            for track_id in found_tracks:
                try:
                    track = await spotify_client.get_track(track_id)
                    track_details.append(track)
                except Exception:
                    continue
            
            filtered_track_details = track_details
            filtered_track_details = apply_ruleset_filters(filtered_track_details, ruleset)
            
            found_tracks = [track["id"] for track in filtered_track_details]
        
        # Trim to num_songs
        if len(found_tracks) > num_songs:
            found_tracks = found_tracks[:num_songs]
        
        # If we have source tracks, combine them
        if source_tracks:
            source_track_ids = [track['id'] for track in source_tracks]
            found_tracks.extend(source_track_ids)
            # Remove duplicates
            found_tracks = list(set(found_tracks))
        
        # Trim to num_songs
        if len(found_tracks) > num_songs:
            found_tracks = found_tracks[:num_songs]
    
    # Handle daily drive special case and name conflicts
    if is_daily_drive:
        # Override name for daily drive
        if timezone:
            try:
                tz = ZoneInfo(timezone)
            except Exception:
                # Fallback to local timezone if invalid timezone provided
                tz = datetime.now().astimezone().tzinfo
        else:
            # Default to server's local timezone
            tz = datetime.now().astimezone().tzinfo
        
        day_name = datetime.now(tz).strftime('%A')
        playlist_name = f"Daily Drive - {day_name}"
        
        # Ensure guidelines has a value for daily drive
        if not guidelines:
            guidelines = f"Daily drive playlist for {day_name}"
        
        # (Deletion of any existing playlist with this name is handled centrally
        # after the playlist name is finalized so it applies to all playlist types.)
        
        # Add day intro as first track
        day_enum = day_name.upper()
        if hasattr(DayIntros, day_enum):
            intro_track_id = getattr(DayIntros, day_enum).value
            found_tracks.insert(0, intro_track_id)
    else:
        # For non-daily-drive playlists, ensure name uniqueness by allowing
        # an existing playlist with the same name to be removed. Actual deletion
        # happens after the name is finalized so it applies to both cases.
        pass

    # At this point `playlist_name` is finalized for both daily-drive and
    # non-daily-drive cases. Remove any existing playlists with the same name
    # before creating the new one.
    try:
        all_playlists = await spotify_client.get_user_playlists()
        existing_playlists = [p for p in all_playlists if p.get('name') == playlist_name]
    except Exception as e:
        print(f"Warning: Failed to fetch playlists to check for duplicates: {e}")
        existing_playlists = []

    for existing in existing_playlists:
        try:
            await spotify_client.delete_playlist(existing['id'])
            print(f"Deleted existing playlist: {existing['id']}")
        except Exception as e:
            print(f"Warning: Failed to delete playlist {existing.get('id')}: {e}")
        # Delete from database regardless
        try:
            await db.execute(delete(Playlist).where(Playlist.spotify_playlist_id == existing['id']))
        except Exception as e:
            print(f"Warning: Failed to delete playlist from database {existing.get('id')}: {e}")
    
    if existing_playlists:
        await db.commit()
    
    # Create playlist on Spotify
    if not found_tracks and not found_episodes:
        raise ValueError("No tracks or episodes found matching the recommendations")
    
    playlist = await spotify_client.create_playlist(
        name=playlist_name,
        description=playlist_description,
        public=False
    )
    
    playlist_id = playlist["id"]
    spotify_url = playlist.get("external_urls", {}).get("spotify", f"https://open.spotify.com/playlist/{playlist_id}")
    
    # Add tracks and episodes to playlist
    all_items = []
    if found_tracks:
        # Format as spotify:track: URIs
        all_items.extend([f"spotify:track:{track_id}" for track_id in found_tracks])
    if found_episodes:
        # Format as spotify:episode: URIs
        all_items.extend([f"spotify:episode:{episode_id}" for episode_id in found_episodes])
    
    if all_items:
        # For daily drive, add intro at position 0 first
        if is_daily_drive and all_items:
            await spotify_client.add_items_to_playlist(playlist_id, [all_items[0]], position=0)
            remaining_items = all_items[1:]
        else:
            remaining_items = all_items
        
        # Add remaining items in batches
        for i in range(0, len(remaining_items), 100):
            batch = remaining_items[i:i+100]
            await spotify_client.add_items_to_playlist(playlist_id, batch)
    
    # Store playlist in database
    db_playlist = Playlist(
        user_id=user_id,
        spotify_playlist_id=playlist_id,
        name=playlist_name,
        guidelines_used=guidelines or "Daily Drive",
        rulesets_applied=[ruleset.name] if ruleset else []
    )
    db.add(db_playlist)
    await db.commit()
    
    return PlaylistCreateResponse(
        playlist_id=playlist_id,
        name=playlist_name,
        spotify_url=spotify_url,
        rulesets_applied=[ruleset.name] if ruleset else [],
        tracks_count=len(found_tracks) + len(found_episodes) - (1 if is_daily_drive else 0)
    )
