from cloudflare import Cloudflare, CloudflareError
import waitress
from werkzeug.exceptions import HTTPException
from flask import Flask, has_request_context, send_from_directory, jsonify, request
from logredactor import RedactingFilter
import logging
import os
import re


class TokenPatterns:
    # The token is only known per request, so the patterns are generated for every log record.
    def __iter__(self):
        token = request.args.get('token') if has_request_context() else None
        if token:
            yield re.escape(token)
            # Exception messages may show the token escaped, e.g. if it contains a line break.
            yield re.escape(repr(token)[1:-1])


class TokenFilter(RedactingFilter):
    def filter(self, record):
        # RedactingFilter turns all arguments into strings, which breaks messages with %d or %f.
        record.msg, record.args = record.getMessage(), ()
        return super().filter(record)


# The filter is attached to the handler, so it also covers the loggers of the libraries.
# It does not redact tracebacks: do not use logger.exception() or exc_info.
redacting_filter = TokenFilter(TokenPatterns(), default_mask='***')
handler = logging.StreamHandler()
handler.addFilter(redacting_filter)
logging.basicConfig(level=logging.INFO, format='%(message)s', handlers=[handler])
logging.getLogger('httpx').setLevel(logging.WARNING)  # do not log every API request
logger = logging.getLogger(__name__)

app = Flask(__name__)


def update_records(cf, zone_id, name, ips, limit=None):
    # Updates existing A/AAAA records only and keeps their proxy status and TTL.
    # Both types are independent: if one is missing or fails, the other is still updated.
    found = False
    errors = []
    for record_type, ip in ips.items():
        if not ip:
            continue
        try:
            records = cf.dns.records.list(zone_id=zone_id, name={'exact': name}, match='all', type=record_type).result
            if not records:
                logger.info('{} record for {} does not exist, skipped.'.format(record_type, name))
            for record in records[:limit]:
                found = True
                if record.content == ip:
                    continue
                logger.info('name: {} type: {} content: {} proxied: {} ttl: {}'.format(
                    record.name, record_type, ip, record.proxied, record.ttl))
                cf.dns.records.update(record.id, zone_id=zone_id, name=record.name, type=record_type, content=ip,
                                      proxied=record.proxied, ttl=record.ttl)
        except Exception as e:
            errors.append('{}: {}'.format(record_type, redacting_filter.redact(str(e))))
    return found, errors


@app.errorhandler(Exception)
def handle_error(e):
    code = 500
    if isinstance(e, HTTPException):
        code = e.code
    logger.error('Error: {}'.format(e))
    logger.error('Route: {}'.format(request.path))
    return jsonify(error=str(e)), code


@app.route('/', methods=['GET'])
def main():
    logger.info('Main!')
    token = request.args.get('token')
    zone = request.args.get('zone')
    record_name = request.args.get('record')
    ipv4 = request.args.get('ipv4')
    ipv6 = request.args.get('ipv6')

    if not token:
        logger.error('Missing token URL parameter.')
        return jsonify({'status': 'error', 'message': 'Missing token URL parameter.'}), 400
    if not zone:
        logger.error('Missing zone URL parameter.')
        return jsonify({'status': 'error', 'message': 'Missing zone URL parameter.'}), 400
    if not ipv4 and not ipv6:
        logger.error('Missing ipv4 or ipv6 URL parameter.')
        return jsonify({'status': 'error', 'message': 'Missing ipv4 or ipv6 URL parameter.'}), 400
    if not record_name:
    	logger.info('No record name specified. Use zone name {} record'.format(zone))
    	record_name = zone

    cf = Cloudflare(api_token=token)

    try:
        zones = cf.zones.list(name=zone).result

        if not zones:
            logger.error('Zone {} does not exist.'.format(zone))
            return jsonify({'status': 'error', 'message': 'Zone {} does not exist.'.format(zone)}), 404

        ips = {'A': ipv4, 'AAAA': ipv6}
        messages = []

        found, errors = update_records(cf, zones[0].id, record_name, ips, limit=1)
        if errors:
            messages.append('Record {} failed: {}'.format(record_name, '; '.join(errors)))
            logger.error(messages[-1])
        main_missing = not found and not errors

        extra_record = 'unproxied.{}'.format(zone)
        if record_name.lower() != extra_record.lower():
            found, errors = update_records(cf, zones[0].id, extra_record, ips)
            if errors:
                messages.append('Extra record {} failed: {}'.format(extra_record, '; '.join(errors)))
                logger.error(messages[-1])
            elif found:
                logger.info('Extra record {} OK.'.format(extra_record))
            else:
                logger.info('Extra record {} does not exist, skipped.'.format(extra_record))

        if messages:
            return jsonify({'status': 'error', 'message': ' '.join(messages)}), 500
        if main_missing:
            message = 'No matching A or AAAA record for {} exists.'.format(record_name)
            logger.error(message)
            return jsonify({'status': 'error', 'message': message}), 404
    except CloudflareError as e:
        logger.error(str(e))
        return jsonify({'status': 'error', 'message': str(e)}), 500

    logger.info('Update successful.')
    return jsonify({'status': 'success', 'message': 'Update successful.'}), 200


@app.route('/healthz', methods=['GET'])
def healthz():
    logger.info('Health check!')
    return jsonify({'status': 'success', 'message': 'OK'}), 200


@app.route('/favicon.ico', methods=['GET'])
def favicon():
    logger.info('Favicon!')
    return send_from_directory(os.path.join(app.root_path, 'static'),
                               'favicon.ico', mimetype='image/vnd.microsoft.icon')


app.secret_key = os.urandom(24)
waitress.serve(app, host='0.0.0.0', port=80)
