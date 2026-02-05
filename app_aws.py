"""
app_aws.py
Flask application for BloodSync using AWS DynamoDB as the backend storage.
SNS removed as requested — no notifications are sent.

Notes:
- The app attempts to use DynamoDB tables named: Donors, Requestors, BloodRequests,
  Donations, Assignments, Inventory. If tables are not reachable the app falls
  back to in-memory dictionaries to avoid crashing during local development.
"""
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from datetime import datetime
from decimal import Decimal
import uuid
import os
import boto3
from botocore.exceptions import ClientError, NoCredentialsError

app = Flask(__name__)
app.secret_key = 'bloodsync-aws-key'

# AWS Configuration
REGION = os.environ.get('AWS_REGION', 'us-east-1')
dynamodb = boto3.resource('dynamodb', region_name=REGION)

# Table names used by this app
TABLE_NAMES = {
    'donors': 'Donors',
    'requestors': 'Requestors',
    'requests': 'BloodRequests',
    'donations': 'Donations',
    'assignments': 'Assignments',
    'inventory': 'Inventory'
}

# Try to obtain table objects; if not available, fall back to in-memory stores
def _get_table(name):
    try:
        return dynamodb.Table(name)
    except Exception:
        return None

tables = {k: _get_table(v) for k, v in TABLE_NAMES.items()}

# In-memory fallbacks
donors_db = {}
requestors_db = {}
blood_requests_db = {}
donations_db = {}
assignments_db = {}
inventory_db = {}

# Compatibility data (same as in the main app)
BLOOD_COMPATIBILITY = {
    'A+': ['A+', 'AB+'],
    'A-': ['A+', 'A-', 'AB+', 'AB-'],
    'B+': ['B+', 'AB+'],
    'B-': ['B+', 'B-', 'AB+', 'AB-'],
    'AB+': ['AB+'],
    'AB-': ['AB+', 'AB-'],
    'O+': ['O+', 'A+', 'B+', 'AB+'],
    'O-': ['O+', 'O-', 'A+', 'A-', 'B+', 'B-', 'AB+', 'AB-']
}

RECEIVE_COMPATIBILITY = {
    'A+': ['A+', 'A-', 'O+', 'O-'],
    'A-': ['A-', 'O-'],
    'B+': ['B+', 'B-', 'O+', 'O-'],
    'B-': ['B-', 'O-'],
    'AB+': ['A+', 'A-', 'B+', 'B-', 'AB+', 'AB-', 'O+', 'O-'],
    'AB-': ['A-', 'B-', 'AB-', 'O-'],
    'O+': ['O+', 'O-'],
    'O-': ['O-']
}

# --- DynamoDB helper functions with fallback ---
def db_get(table_key, key):
    t = tables.get(table_key)
    if t:
        try:
            resp = t.get_item(Key=key)
            return resp.get('Item')
        except (ClientError, NoCredentialsError):
            # AWS call failed or no credentials configured — fall back to in-memory
            pass
    # fallback
    if table_key == 'donors':
        return donors_db.get(key.get('donor_id'))
    if table_key == 'requestors':
        return requestors_db.get(key.get('requestor_id'))
    if table_key == 'requests':
        return blood_requests_db.get(key.get('request_id'))
    return None

def db_put(table_key, item):
    t = tables.get(table_key)
    if t:
        try:
            # DynamoDB does not accept Python floats; convert floats to Decimal
            def _convert_floats_to_decimal(obj):
                if isinstance(obj, dict):
                    return {k: _convert_floats_to_decimal(v) for k, v in obj.items()}
                if isinstance(obj, list):
                    return [_convert_floats_to_decimal(v) for v in obj]
                if isinstance(obj, float):
                    return Decimal(str(obj))
                return obj

            safe_item = _convert_floats_to_decimal(item)
            t.put_item(Item=safe_item)
            return True
        except (ClientError, NoCredentialsError):
            # Fall back to in-memory on AWS errors or missing credentials
            pass
    # fallback
    if table_key == 'donors':
        donors_db[item['donor_id']] = item
        return True
    if table_key == 'requestors':
        requestors_db[item['requestor_id']] = item
        return True
    if table_key == 'requests':
        blood_requests_db[item['request_id']] = item
        return True
    if table_key == 'donations':
        donations_db[item['donation_id']] = item
        return True
    if table_key == 'assignments':
        assignments_db[item['assignment_id']] = item
        return True
    return False

def db_scan(table_key):
    t = tables.get(table_key)
    if t:
        try:
            resp = t.scan()
            return resp.get('Items', [])
        except (ClientError, NoCredentialsError):
            # If AWS credentials are missing or scan fails, fall back to in-memory
            pass
    # fallback
    if table_key == 'donors':
        return list(donors_db.values())
    if table_key == 'requestors':
        return list(requestors_db.values())
    if table_key == 'requests':
        return list(blood_requests_db.values())
    if table_key == 'donations':
        return list(donations_db.values())
    if table_key == 'assignments':
        return list(assignments_db.values())
    return []

# --- Utility functions (adapted from original app) ---
def generate_id(prefix='ID'):
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"

def can_donate(last_donation_date):
    if not last_donation_date:
        return True
    try:
        last = datetime.strptime(last_donation_date, '%Y-%m-%d')
        return (datetime.now() - last).days >= 56
    except Exception:
        return True

def calculate_donor_eligibility(donor):
    score = 100
    age = donor.get('age', 0)
    if 25 <= age <= 45:
        score += 10
    elif age < 18 or age > 65:
        score -= 50
    if not donor.get('available', True):
        score -= 100
    last_donation = donor.get('last_donation')
    if last_donation:
        try:
            days_since = (datetime.now() - datetime.strptime(last_donation, '%Y-%m-%d')).days
            if days_since > 90:
                score += 5
        except Exception:
            pass
    else:
        score += 10
    total_donations = donor.get('total_donations', 0)
    score += min(total_donations * 2, 20)
    return max(0, min(score, 150))

def get_compatible_donors(recipient_blood_group, location=None):
    compatible_bgs = RECEIVE_COMPATIBILITY.get(recipient_blood_group, [])
    donors = db_scan('donors')
    results = []
    for d in donors:
        if d.get('blood_group') in compatible_bgs and d.get('available') and d.get('status') == 'active':
            if location:
                if location.lower() in d.get('city', '').lower() or location.lower() in d.get('state', '').lower():
                    results.append(d)
            else:
                results.append(d)
    results.sort(key=lambda x: (x.get('last_donation') or '1900-01-01'), reverse=True)
    return results

def match_blood_request(request_data):
    blood_group = request_data['blood_group']
    units_needed = request_data['units_needed']
    location = request_data.get('location', '')
    compatible_donors = get_compatible_donors(blood_group, location)
    scored = []
    for donor in compatible_donors:
        scored.append({
            **donor,
            'match_score': calculate_donor_eligibility(donor),
            'can_donate_now': can_donate(donor.get('last_donation'))
        })
    scored.sort(key=lambda x: x['match_score'], reverse=True)
    inventory_items = db_scan('inventory')
    inventory_map = {i['blood_group']: int(i.get('units', 0)) for i in inventory_items}
    inventory_available = inventory_map.get(blood_group, 0)
    remaining_units = units_needed - request_data.get('fulfilled_units', 0)
    return {
        'exact_match_inventory': inventory_available,
        'compatible_donors': scored[:10],
        'total_compatible': len(scored),
        'fulfillable': inventory_available >= remaining_units or len(scored) > 0,
        'remaining_units': remaining_units
    }

# --- Routes (minimal set mirroring original app) ---
@app.route('/')
def home():
    recent = sorted(db_scan('requests'), key=lambda x: x.get('created_at') or '', reverse=True)[:5]
    requests_list = db_scan('requests')
    inventory_items = db_scan('inventory')

    # build inventory map expected by templates (ensure all blood groups present)
    inventory_map = {}
    for item in inventory_items:
        bg = item.get('blood_group') or item.get('group') or 'Unknown'
        inventory_map[bg] = {
            'units': int(item.get('units', 0)),
            'donors': item.get('donors') or []
        }

    # ensure every standard blood group exists in inventory_map
    BLOOD_GROUPS = sorted(set(list(BLOOD_COMPATIBILITY.keys()) + list(RECEIVE_COMPATIBILITY.keys())))
    for bg in BLOOD_GROUPS:
        inventory_map.setdefault(bg, {'units': 0, 'donors': []})

    stats = {
        'total_donors': len(db_scan('donors')),
        'total_requests': len(requests_list),
        'fulfilled_requests': sum(1 for r in requests_list if r.get('status') == 'fulfilled'),
        'total_units': sum(int(i.get('units', 0)) for i in inventory_items),
        'inventory': inventory_map
    }
    return render_template('index.html', recent_requests=recent, stats=stats)

@app.route('/donor/register', methods=['GET', 'POST'])
def donor_register():
    if request.method == 'POST':
        donor_id = generate_id('DON')
        donor = {
            'donor_id': donor_id,
            'name': request.form['name'],
            'email': request.form['email'],
            'phone': request.form['phone'],
            'age': int(request.form.get('age', 0)),
            'gender': request.form.get('gender', ''),
            'blood_group': request.form.get('blood_group', ''),
            'weight': float(request.form.get('weight', 0)),
            'address': request.form.get('address', ''),
            'city': request.form.get('city', ''),
            'state': request.form.get('state', ''),
            'pincode': request.form.get('pincode', ''),
            'medical_history': request.form.get('medical_history', 'None'),
            'available': True,
            'status': 'active',
            'total_donations': 0,
            'last_donation': None,
            'registered_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        db_put('donors', donor)
        # set session then show explicit registration success page
        session['donor_id'] = donor_id
        flash(f'Registered. Donor ID: {donor_id}', 'success')
        return redirect(url_for('registration_success', role='donor', entity_id=donor_id))
    return render_template('donor_register.html')

@app.route('/request-blood', methods=['GET', 'POST'])
def request_blood():
    if request.method == 'POST':
        request_id = generate_id('BR')
        req = {
            'request_id': request_id,
            'requestor_id': request.form.get('requestor_id', 'GUEST'),
            'patient_name': request.form['patient_name'],
            'blood_group': request.form['blood_group'],
            'units_needed': int(request.form['units_needed']),
            'hospital_name': request.form.get('hospital_name', ''),
            'city': request.form.get('city', ''),
            'state': request.form.get('state', ''),
            'contact_name': request.form.get('contact_name', ''),
            'contact_phone': request.form.get('contact_phone', ''),
            'urgency': request.form.get('urgency', 'normal'),
            'required_date': request.form.get('required_date', ''),
            'status': 'pending',
            'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'matched_donors': [],
            'fulfilled_units': 0,
            'inventory_used': 0
        }
        db_put('requests', req)
        match = match_blood_request(req)
        req['matched_donors'] = [d.get('donor_id') for d in match['compatible_donors']]
        db_put('requests', req)
        flash(f'Request created: {request_id}', 'success')
        return redirect(url_for('request_success', request_id=request_id))
    return render_template('request_blood.html')

@app.route('/request/<request_id>')
def request_details(request_id):
    req = db_get('requests', {'request_id': request_id})
    if not req:
        flash('Request not found', 'error')
        return redirect(url_for('home'))
    match = match_blood_request(req)
    return render_template('request_details.html', request=req, match_results=match)


@app.route('/fulfill/<request_id>', methods=['POST'])
def fulfill_request(request_id):
    req = db_get('requests', {'request_id': request_id})
    if not req:
        flash('Request not found', 'error')
        return redirect(url_for('home'))

    try:
        units = int(request.form.get('units_fulfilled', 0))
    except Exception:
        units = 0

    # Update fulfilled units and status
    req['fulfilled_units'] = req.get('fulfilled_units', 0) + units
    if req['fulfilled_units'] >= req.get('units_needed', 0):
        req['status'] = 'fulfilled'
    else:
        req['status'] = 'partial'

    # Reduce inventory if present
    inventory_items = db_scan('inventory')
    for item in inventory_items:
        bg = item.get('blood_group') or item.get('group')
        if bg and bg == req.get('blood_group'):
            cur = int(item.get('units', 0))
            item['units'] = max(0, cur - units)
            db_put('inventory', item)
            break

    db_put('requests', req)
    flash('Request updated', 'success')
    return redirect(url_for('request_details', request_id=request_id))

@app.route('/api/statistics')
def api_statistics():
    donors = db_scan('donors')
    requests = db_scan('requests')
    inventory = db_scan('inventory')
    total_units = sum(int(i.get('units', 0)) for i in inventory)
    return jsonify({
        'total_donors': len(donors),
        'total_requests': len(requests),
        'total_units': total_units
    })


# Minimal auth/dashboard routes so templates using url_for() don't fail
@app.route('/donor/login', methods=['GET', 'POST'])
def donor_login():
    if request.method == 'POST':
        # For local/dev: accept any login and set session
        session['donor_id'] = request.form.get('donor_id') or 'DON-GUEST'
        flash('Logged in as donor', 'success')
        return redirect(url_for('home'))
    return render_template('donor_login.html')


@app.route('/donor/dashboard')
def donor_dashboard():
    donor_id = session.get('donor_id')
    donor = None
    if donor_id:
        donor = db_get('donors', {'donor_id': donor_id})

    # Donation history and simple availability for template
    donations = db_scan('donations')
    donation_history = [d for d in donations if d.get('donor_id') == donor_id] if donor_id else []
    can_donate_now = can_donate(donor.get('last_donation')) if donor else False

    # Available requests donor can help (simple compatibility check)
    available_requests = []
    if donor:
        donor_bg = donor.get('blood_group')
        can_donate_to = BLOOD_COMPATIBILITY.get(donor_bg, [])
        for r in db_scan('requests'):
            if r.get('blood_group') in can_donate_to and r.get('status') in ['pending', 'partial']:
                remaining = r.get('units_needed', 0) - r.get('fulfilled_units', 0)
                available_requests.append({**r, 'remaining_units': remaining})

    # Assigned requests - not implemented: provide empty list to satisfy template
    assigned_requests = []

    return render_template('donor_dashboard.html', donor=donor, donation_history=donation_history,
                           can_donate_now=can_donate_now, assigned_requests=assigned_requests,
                           available_requests=available_requests)


@app.route('/requestor/login', methods=['GET', 'POST'])
def requestor_login():
    if request.method == 'POST':
        session['requestor_id'] = request.form.get('requestor_id') or 'REQ-GUEST'
        flash('Logged in as requestor', 'success')
        return redirect(url_for('home'))
    return render_template('requestor_login.html')


@app.route('/requestor/dashboard')
def requestor_dashboard():
    requestor_id = session.get('requestor_id')
    requestor = None
    if requestor_id:
        requestor = db_get('requestors', {'requestor_id': requestor_id})
    # Minimal context to satisfy template expectations
    my_requests = [r for r in db_scan('requests') if r.get('requestor_id') == requestor_id] if requestor_id else []
    stats = {
        'total_donors': len(db_scan('donors')),
        'total_requests': len(db_scan('requests')),
        'total_units': sum(int(i.get('units', 0)) for i in db_scan('inventory'))
    }
    return render_template('requestor_dashboard.html', requestor=requestor, my_requests=my_requests, stats=stats)


# Register as requestor
@app.route('/requestor/register', methods=['GET', 'POST'])
def requestor_register():
    if request.method == 'POST':
        requestor_id = generate_id('REQ')
        req = {
            'requestor_id': requestor_id,
            'name': request.form.get('name'),
            'email': request.form.get('email'),
            'phone': request.form.get('phone'),
            'city': request.form.get('city', ''),
            'state': request.form.get('state', ''),
            'registered_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        db_put('requestors', req)
        # set session and show explicit registration success page
        session['requestor_id'] = requestor_id
        flash(f'Requestor registered: {requestor_id}', 'success')
        return redirect(url_for('registration_success', role='requestor', entity_id=requestor_id))
    return render_template('requestor_register.html')


# Update donor profile
@app.route('/donor/update/<donor_id>', methods=['POST'])
def donor_update(donor_id):
    donor = db_get('donors', {'donor_id': donor_id})
    if not donor:
        flash('Donor not found', 'error')
        return redirect(url_for('donor_dashboard'))
    # update allowed fields
    for field in ['phone', 'address', 'city', 'state', 'pincode', 'emergency_contact', 'preferred_contact_time']:
        if field in request.form:
            donor[field] = request.form.get(field)
    db_put('donors', donor)
    flash('Profile updated', 'success')
    return redirect(url_for('donor_dashboard'))


# Donor confirms a donation for an assignment
@app.route('/donor/confirm/<assignment_id>', methods=['POST'])
def donor_confirm_donation(assignment_id):
    # Minimal implementation: mark assignment as fulfilled and record a donation
    assignment = None
    for a in db_scan('assignments'):
        if a.get('assignment_id') == assignment_id:
            assignment = a
            break
    if not assignment:
        flash('Assignment not found', 'error')
        return redirect(url_for('donor_dashboard'))
    units = int(request.form.get('units_donated', 0))
    donation = {
        'donation_id': generate_id('DN'),
        'donor_id': assignment.get('donor_id'),
        'donor_name': assignment.get('donor_name', ''),
        'blood_group': assignment.get('blood_group', ''),
        'units': units,
        'donation_date': datetime.now().strftime('%Y-%m-%d'),
        'donation_center': request.form.get('donation_center', '')
    }
    db_put('donations', donation)
    assignment['status'] = 'completed'
    db_put('assignments', assignment)
    flash('Donation confirmed. Thank you!', 'success')
    return redirect(url_for('donor_dashboard'))


# Donor accepts a request
@app.route('/donor/accept/<donor_id>/<request_id>', methods=['POST'])
def donor_accept_request(donor_id, request_id):
    # create assignment
    units_offered = int(request.form.get('units_offered', 1))
    assignment_id = generate_id('ASGN')
    assignment = {
        'assignment_id': assignment_id,
        'donor_id': donor_id,
        'request_id': request_id,
        'units_offered': units_offered,
        'status': 'accepted',
        'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    }
    db_put('assignments', assignment)
    flash('Request accepted — assignment created', 'success')
    return redirect(url_for('donor_dashboard'))


# Search donors
@app.route('/search-donors', methods=['GET', 'POST'])
def search_donors():
    search_performed = False
    results = []
    
    if request.method == 'POST':
        bg = request.form.get('blood_group', '')
        location = request.form.get('location', '')
        search_performed = True
        
        # Search donors by blood group and location
        all_donors = db_scan('donors')
        for donor in all_donors:
            bg_match = not bg or donor.get('blood_group') == bg
            location_match = not location or location.lower() in str(donor.get('city', '')).lower() or location.lower() in str(donor.get('state', '')).lower()
            if bg_match and location_match and donor.get('is_available'):
                results.append(donor)
    else:
        # GET request - show search form with optional query params
        q = request.args.get('q', '')
        bg = request.args.get('blood_group')
        if q or bg:
            results = get_compatible_donors(bg or '', q)
            search_performed = True
    
    return render_template('search_donors.html', results=results, search_performed=search_performed)


# Blood inventory view
@app.route('/inventory')
def blood_inventory_view():
    items = db_scan('inventory')
    # Build inventory mapping expected by template (keys = blood group)
    inventory_map = {}
    for item in items:
        bg = item.get('blood_group') or item.get('group') or 'Unknown'
        units = int(item.get('units', 0))
        donors = item.get('donors') or []
        inventory_map[bg] = {
            'units': units,
            'donors': donors
        }

    # Compute stats used by the template
    requests_list = db_scan('requests')
    # ensure all blood groups present
    BLOOD_GROUPS = sorted(set(list(BLOOD_COMPATIBILITY.keys()) + list(RECEIVE_COMPATIBILITY.keys())))
    for bg in BLOOD_GROUPS:
        inventory_map.setdefault(bg, {'units': 0, 'donors': []})

    stats = {
        'total_donors': len(db_scan('donors')),
        'total_requests': len(requests_list),
        'fulfilled_requests': sum(1 for r in requests_list if r.get('status') == 'fulfilled'),
        'total_units': sum(int(i.get('units', 0)) for i in items),
        'critical_groups': [bg for bg, v in inventory_map.items() if v['units'] < 20],
        'inventory': inventory_map
    }

    return render_template('blood_inventory.html', inventory=inventory_map, stats=stats)


# Admin dashboard
@app.route('/admin')
def admin_dashboard():
    donors = db_scan('donors')
    requests_list = db_scan('requests')
    donations = db_scan('donations')
    inventory_items = db_scan('inventory')
    # build inventory map
    inventory_map = {}
    for item in inventory_items:
        bg = item.get('blood_group') or item.get('group') or 'Unknown'
        inventory_map[bg] = {'units': int(item.get('units', 0))}

    stats = {
        'total_donors': len(donors),
        'total_requestors': len(db_scan('requestors')),
        'total_requests': len(requests_list),
        'active_requests': sum(1 for r in requests_list if r.get('status') in ['pending', 'partial']),
        'fulfilled_requests': sum(1 for r in requests_list if r.get('status') == 'fulfilled'),
        'total_units': sum(int(i.get('units', 0)) for i in inventory_items),
        'inventory': inventory_map
    }
    return render_template('admin_dashboard.html', stats=stats, donors=donors, requests=requests_list, donations=donations)


@app.route('/about')
def about():
    return render_template('about.html')


# Registration success page
@app.route('/registration-success/<role>/<entity_id>')
def registration_success(role, entity_id):
    return render_template('registration_success.html', role=role, entity_id=entity_id)


# Request submission success
@app.route('/request-success/<request_id>')
def request_success(request_id):
    return render_template('request_success.html', request_id=request_id)

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
