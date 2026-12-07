from flask import render_template, redirect, url_for, request, send_from_directory, abort, jsonify
from flask_login import login_required, current_user
from app.main import bp
from app.models import UsageLog
from app import db
from app.budget_catalog import BUDGET_ROOT, load_budget_catalog, is_allowed_budget_media_path
from app.weather import ensure_mms_synoptic_chart, fetch_weather_forecast
from app.weather_cyclones import fetch_active_cyclones
from app.mms_cyclone import enrich_mms_storm_with_positions, fetch_mms_current_cyclone
from app.jtwc_cyclone import apply_island_distances, build_storm_from_rammb_jtwc
from app.cloud_layer import ensure_cloud_overlay
from datetime import datetime

@bp.route('/')
def index():
    """Home page - redirect to image creator if logged in"""
    if current_user.is_authenticated:
        return redirect(url_for('main.image_creator'))
    return redirect(url_for('auth.login'))

@bp.route('/image_creator')
@login_required
def image_creator():
    """Social Image Creator tool"""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='image_creator').first()
    config_dict = config.get_config() if config else {}
    
    # Log usage
    log_usage('image_creator')
    
    return render_template('tools/image_creator.html', template_config=config_dict)

@bp.route('/turf_creator')
@login_required
def turf_creator():
    """Turf Magazine Image Creator tool (Turf logo top-right)"""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='image_creator').first()
    config_dict = config.get_config() if config else {}

    log_usage('turf_creator')

    return render_template('tools/image_creator.html', template_config=config_dict, force_turf_top_right=True)

@bp.route('/budget_creator')
@login_required
def budget_creator():
    """Budget Speech 2026-2027 Image Creator with themed illustrations"""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='image_creator').first()
    config_dict = config.get_config() if config else {}

    log_usage('budget_creator')

    return render_template(
        'tools/image_creator.html',
        template_config=config_dict,
        budget_mode=True,
        budget_themes=load_budget_catalog(),
    )

@bp.route('/budget-media/<path:subpath>')
@login_required
def budget_media(subpath):
    """Serve standardized budget speech images (login required)."""
    if not is_allowed_budget_media_path(subpath):
        abort(404)
    return send_from_directory(BUDGET_ROOT, subpath)

@bp.route('/weather_creator')
@login_required
def weather_creator():
    """Weather Maker — Post layout with Mauritius forecast fetch."""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='image_creator').first()
    config_dict = config.get_config() if config else {}

    log_usage('weather_creator')

    return render_template(
        'tools/image_creator.html',
        template_config=config_dict,
        weather_mode=True,
    )

@bp.route('/api/weather')
@login_required
def api_weather():
    """Fetch MMS French bulletin excerpt + Tomorrow.io multi-day forecast."""
    force = request.args.get('refresh') in ('1', 'true', 'yes')
    result = fetch_weather_forecast(force=force)
    if result.get('error') and not result.get('days') and not result.get('mms_bulletin'):
        return jsonify({
            'success': False,
            'error': result.get('error') or 'Weather fetch failed',
            'weather_brief': '',
            'mms_bulletin': '',
            'mms_details': [],
            'mms_today': None,
            'weather_days': [],
            'synoptic_chart_url': result.get('synoptic_chart_url'),
        }), 500

    return jsonify({
        'success': True,
        'weather_brief': result.get('brief') or '',
        'mms_bulletin': result.get('mms_bulletin') or '',
        'mms_details': result.get('mms_details') or [],
        'mms_today': result.get('mms_today'),
        'weather_days': result.get('days') or [],
        'synoptic_chart_url': result.get('synoptic_chart_url'),
        'synoptic_chart_source': result.get('synoptic_chart_source'),
        'weather_error': result.get('error'),
        'mms_from_cache': bool(result.get('mms_from_cache')),
    })


@bp.route('/api/weather/synoptic')
@login_required
def api_weather_synoptic():
    """Return (or refresh) the restyled MMS synoptic chart PNG metadata."""
    force = request.args.get('refresh') in ('1', 'true', 'yes')
    synoptic = ensure_mms_synoptic_chart(force=force)
    if not synoptic.get('url'):
        return jsonify({
            'success': False,
            'error': synoptic.get('error') or 'Synoptic chart unavailable',
        }), 502
    return jsonify({
        'success': True,
        'synoptic_chart_url': synoptic.get('url'),
        'synoptic_chart_source': synoptic.get('source_url'),
        'error': synoptic.get('error'),
    })


@bp.route('/api/weather/cyclones')
@login_required
def api_weather_cyclones():
    """Active tropical cyclones on the synoptic map (RAMMB/CIRA)."""
    force = request.args.get('refresh') in ('1', 'true', 'yes')
    result = fetch_active_cyclones(force=force)
    status = 200 if result.get('success') or result.get('cyclones') else 502
    return jsonify({
        'success': bool(result.get('success')),
        'cyclones': result.get('cyclones') or [],
        'source': result.get('source'),
        'source_url': result.get('source_url'),
        'bounds': result.get('bounds'),
        'fetched_at': result.get('fetched_at'),
        'error': result.get('error'),
        'stale': bool(result.get('stale')),
    }), status


@bp.route('/cyclone_creator')
@login_required
def cyclone_creator():
    """Cyclone Tracker — synoptic map + MMS storm data + RAMMB positions."""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='image_creator').first()
    config_dict = config.get_config() if config else {}

    log_usage('cyclone_creator')

    return render_template(
        'tools/image_creator.html',
        template_config=config_dict,
        cyclone_mode=True,
    )


@bp.route('/api/cyclone')
@login_required
def api_cyclone():
    """Cyclone Tracker: RAMMB + JTWC by default; MMS optional (often unreachable)."""
    force = request.args.get('refresh') in ('1', 'true', 'yes')
    # Fetch button (refresh=1) must re-scrape RAMMB; otherwise serve cache-first
    positions = fetch_active_cyclones(force=force)
    cyclones = positions.get('cyclones') or []

    # Primary payload without MMS (reachable from Singapore droplet)
    storm = build_storm_from_rammb_jtwc(cyclones)
    data_source = (storm or {}).get('data_source') or 'rammb'

    # Soft MMS: refresh when asked; otherwise cache / quick attempt
    mms = fetch_mms_current_cyclone(force=force)
    mms_error = mms.get('error')
    mms_storm = mms.get('storm') if mms.get('success') else None
    if mms_storm:
        mms_storm = enrich_mms_storm_with_positions(mms_storm, cyclones)
        # If names match, keep RAMMB/JTWC KPIs but adopt MMS remarks when present
        if storm and mms_storm:
            n1 = str(storm.get('name') or '').upper()
            n2 = str(mms_storm.get('name') or '').upper()
            if n1 and n2 and (n1 == n2 or n1 in n2 or n2 in n1):
                if mms_storm.get('pressure') and not storm.get('pressure'):
                    storm['pressure'] = mms_storm.get('pressure')
                storm['mms_merged'] = True
        elif not storm and mms_storm:
            storm = mms_storm
            data_source = 'mms'

    # Always derive MU / Rodrigues distances from cyclone coordinates when known
    if storm:
        apply_island_distances(storm)

    try:
        synoptic = ensure_mms_synoptic_chart(force=False)
    except Exception as exc:
        synoptic = {'url': None, 'source_url': None, 'error': str(exc)}

    # Cloud underlay is cache-first (slow to rebuild); toggle loads it on demand
    try:
        cloud = ensure_cloud_overlay(force=False)
    except Exception as exc:
        cloud = {'success': False, 'url': None, 'error': str(exc)}

    ok = bool(storm or cyclones or synoptic.get('url') or cloud.get('url'))
    return jsonify({
        'success': ok,
        'mms_active': bool(storm),
        'mms_storm': storm,
        'data_source': data_source,
        'mms_source_url': mms.get('source_url') or 'https://metservice.intnet.mu/current-cyclone.php',
        'mms_error': mms_error,
        'mms_kept_newer_bulletin': bool(mms.get('kept_newer_bulletin')),
        'cyclones': cyclones,
        'positions_source': positions.get('source'),
        'positions_error': positions.get('error'),
        'synoptic_chart_url': synoptic.get('url'),
        'synoptic_chart_source': synoptic.get('source_url'),
        'synoptic_error': synoptic.get('error'),
        'cloud_overlay_url': cloud.get('url'),
        'cloud_overlay_source': cloud.get('source'),
        'cloud_overlay_error': cloud.get('error'),
    }), (200 if ok else 502)


@bp.route('/api/cyclone/cloud')
@login_required
def api_cyclone_cloud():
    """Cloud cover underlay (NOMADS GFS mid/high) — hard-edged bands for the cyclone map."""
    force = request.args.get('refresh') in ('1', 'true', 'yes')
    try:
        cloud = ensure_cloud_overlay(force=force)
    except Exception as exc:
        cloud = {'success': False, 'url': None, 'error': str(exc)}
    ok = bool(cloud.get('url'))
    return jsonify({
        'success': ok,
        'cloud_overlay_url': cloud.get('url'),
        'cloud_overlay_source': cloud.get('source'),
        'cloud_overlay_error': cloud.get('error'),
        'cached': bool(cloud.get('cached')),
        'stale': bool(cloud.get('stale')),
    }), (200 if ok else 502)


# Backwards-compatible CEB URLs → Cyclone Tracker
@bp.route('/ceb_creator')
@login_required
def ceb_creator_redirect():
    return redirect(url_for('main.cyclone_creator'))


@bp.route('/layout_creator')
@login_required
def layout_creator():
    """Layout Creator tool"""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='layout_creator').first()
    config_dict = config.get_config() if config else {}
    
    # Log usage
    log_usage('layout_creator')
    
    return render_template('tools/layout_creator.html', template_config=config_dict)

@bp.route('/carousel_creator')
@login_required
def carousel_creator():
    """Carousel Creator tool"""
    from app.models import TemplateConfig
    config = TemplateConfig.query.filter_by(tool_name='carousel_creator').first()
    config_dict = config.get_config() if config else {}

    # Log usage
    log_usage('carousel_creator')

    return render_template('tools/carousel_creator.html', template_config=config_dict)

# Backwards-compatible aliases (avoid 404s from old/guessed URLs)
@bp.route('/carousel')
@bp.route('/tools/carousel_creator')
@bp.route('/tools/carousel')
@login_required
def carousel_creator_alias():
    return redirect(url_for('main.carousel_creator'))

# Archived tool routes - functionality integrated into image_creator
# @bp.route('/tools/bulk')
# @login_required
# def bulk():
#     """Bulk Watermarker tool - ARCHIVED: Now integrated into image_creator"""
#     pass

# @bp.route('/tools/quote_creator')
# @login_required
# def quote_creator():
#     """Quote Image Creator tool - ARCHIVED: Now integrated into image_creator"""
#     pass

# @bp.route('/tools/watermarker')
# @login_required
# def watermarker():
#     """Photo Watermarker tool - ARCHIVED"""
#     pass

# @bp.route('/tools/watermarker_1')
# @login_required
# def watermarker_1():
#     """Watermarker LM + Overlay tool - ARCHIVED"""
#     pass

# @bp.route('/tools/mindvalley')
# @login_required
# def mindvalley():
#     """Long Title Creator tool - ARCHIVED"""
#     pass

# @bp.route('/tools/turf_magazine')
# @login_required
# def turf_magazine():
#     """Turf Magazine Image Creator tool - ARCHIVED"""
#     pass

# @bp.route('/tools/turf_magazine_bulk')
# @login_required
# def turf_magazine_bulk():
#     """Turf Magazine Bulk Watermarking tool - ARCHIVED"""
#     pass

def log_usage(tool_name):
    """Log tool usage"""
    try:
        log = UsageLog(
            user_id=current_user.id,
            tool_name=tool_name,
            timestamp=datetime.utcnow(),
            ip_address=request.remote_addr if request else None
        )
        db.session.add(log)
        db.session.commit()
    except Exception as e:
        # Don't fail if logging fails
        db.session.rollback()
        pass
