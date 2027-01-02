"""OpenTelemetry tracing for RWS Flask apps.

It needs Python 3.10 or newer and the ``otel`` extra (``rws-common[otel]``).

Usage::

    from flask import Flask
    from rws_common import otel

    app = Flask(__name__)
    otel.init_app(app, 'pony-service', sample_routes={'api.pony': 10})

    otel.add_field('pony.status', pony_status)

    @otel.traced('do_thing')
    def do_thing():
        ...

    with otel.traced('do_things'):
        ...
"""
import base64
import os
import re
import threading
from fnmatch import fnmatchcase
from importlib import import_module
from importlib.util import find_spec

from flask import has_request_context, request
from opentelemetry import propagate, trace
if os.environ.get('OTEL_EXPORTER_OTLP_PROTOCOL', None) == 'grpc':
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
else:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.propagators.textmap import TextMapPropagator, default_getter, default_setter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import Decision, ParentBased, Sampler, SamplingResult, TraceIdRatioBased
from opentelemetry.trace import NonRecordingSpan, SpanContext, Status, StatusCode, TraceFlags

USE_GOOGLE_AUTH = os.environ.get('OTEL_USE_GOOGLE_AUTH', False) != False

if USE_GOOGLE_AUTH:
    import google.auth
    import google.auth.transport.grpc
    import google.auth.transport.requests
    import grpc
    from google.auth.transport.grpc import AuthMetadataPlugin

__all__ = ['init_app', 'add_field', 'traced']

_tracer = trace.get_tracer('rws_common')

# insane regex to nuke query strings from URLs.  found on stackoverflow, but I forget where.
_QUERY = re.compile(r"""\?[^\s'"),][^\s'"]*""")

# most spans held for one request while waiting for it to finish, to bound memory.
_MAX_HELD_SPANS = 1000

# things we can automagically instrument, if they're installed.  
_INSTRUMENTORS = {
    'requests': 'RequestsInstrumentor',
    'urllib': 'URLLibInstrumentor',
    'sqlalchemy': 'SQLAlchemyInstrumentor',
    'jinja2': 'Jinja2Instrumentor',
}


def init_app(app, service, sample_routes=None, default_sample_rate=2, keep_writes=True):
    """Set up tracing for a Flask app.

    Quick note on sample rates - A sample rate of N keeps 1 in N traces.  So, a sample rate of 1 keeps all traces, a sample rate of 2 keeps half of the traces, and a sample rate of 10 keeps one in ten traces. 
    Additionally, failed requests are always kept with a sample rate of 1, regardless of the configured sample rate. 

    :param app: the Flask application.
    :param service: service name to report.
    :param sample_routes: dict of endpoint name, or glob such as ``'billing.*'``, to sample rate.  ``heartbeat`` defaults to 100.
    :param default_sample_rate: rate for endpoints not in ``sample_routes``. 
    :param keep_writes: keep every non-GET request, whatever its endpoint.
    """
    _init_provider(service, _sampler(sample_routes, default_sample_rate, keep_writes))
    _init_propagation()
    _instrument(app)


def add_field(name, value):
    """Set an attribute on the current span.

    ``None`` is ignored, and values other than strings, booleans and numbers are converted to strings.
    """
    if value is None:
        return
    if not isinstance(value, (str, bool, int, float)):
        value = str(value)
    trace.get_current_span().set_attribute(name, value)


def traced(name):
    """Trace a block of code in a new span. Use it as a decorator or as a context manager.

    :param name: name of the span.
    """
    return _tracer.start_as_current_span(name)


def _sampler(sample_routes, default_sample_rate, keep_writes):
    """Build the sampler, or return None to let ``OTEL_TRACES_SAMPLER`` decide."""
    if 'OTEL_TRACES_SAMPLER' in os.environ:
        return None
    sampler = _EndpointSampler(sample_routes, default_sample_rate, keep_writes)
    # FIXME: caller may be stupid, we may overwrite their sampler if they set theirs up wrong.
    return ParentBased(root=sampler, remote_parent_sampled=sampler, remote_parent_not_sampled=sampler)


def _init_provider(service, sampler):
    """Install the global tracer provider, exporting if an endpoint is set."""
    
    # from: https://docs.cloud.google.com/trace/docs/migrate-to-otlp-endpoints#python_2
    auth_kwargs = {}
    if USE_GOOGLE_AUTH:
        credentials, _ = google.auth.default()
        request = google.auth.transport.requests.Request()
        auth_metadata_plugin = AuthMetadataPlugin(credentials=credentials, request=request)
        channel_creds = grpc.composite_channel_credentials(
            grpc.ssl_channel_credentials(),
            grpc.metadata_call_credentials(auth_metadata_plugin),
        )
        auth_kwargs = { "credentials": channel_creds }
    
    attributes = {} if 'OTEL_SERVICE_NAME' in os.environ else {'service.name': service}
    provider = TracerProvider(resource=Resource.create(attributes), sampler=sampler)
    provider.add_span_processor(_InheritSampleRate())
    if os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') or os.environ.get('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'):
        batch = BatchSpanProcessor(_ScrubbingExporter(OTLPSpanExporter(**auth_kwargs)))
        provider.add_span_processor(_TailSampler(batch))
    trace.set_tracer_provider(provider)


def _init_propagation():
    """Set up the trace headers read and written on requests."""
    if os.environ.get('OTEL_WORKAROUND_OLD_BEELINE'):
        propagate.set_global_textmap(CompositePropagator([propagate.get_global_textmap(), _BeelinePropagator()]))


def _instrument(app):
    """Instrument Flask and whichever supported libraries are installed."""
    FlaskInstrumentor().instrument_app(app)
    app.before_request(_add_endpoint)
    for library, class_name in _INSTRUMENTORS.items():
        if find_spec(library):
            module = import_module('opentelemetry.instrumentation.' + library)
            getattr(module, class_name)().instrument()


def _add_endpoint():
    """Record the Flask endpoint that is handling the request."""
    add_field('flask.endpoint', request.endpoint)


class _EndpointSampler(Sampler):
    """Choose a sample rate by Flask endpoint, recording it as ``SampleRate``.
    
    The parameters are those of :func:`init_app`.
    """

    def __init__(self, sample_routes, default_rate, keep_writes):
        self._routes = {'heartbeat': 100, **(sample_routes or {})}
        self._default_rate = default_rate
        self._keep_writes = keep_writes

    def _sample_rate(self):
        """Return the sample rate for the current request."""
        if not has_request_context():
            return self._default_rate
        if self._keep_writes and request.method != 'GET':
            return 1
        endpoint = request.endpoint
        if not endpoint:
            return self._default_rate
        if endpoint in self._routes:
            return self._routes[endpoint]
        matches = (rate for pattern, rate in self._routes.items() if fnmatchcase(endpoint, pattern))
        return next(matches, self._default_rate)

    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
        parent = trace.get_current_span(parent_context).get_span_context()
        return SamplingResult(Decision.RECORD_AND_SAMPLE,
                              {**(attributes or {}), 'SampleRate': self._sample_rate()},
                              parent.trace_state if parent.is_valid else None)

    def get_description(self):
        return 'EndpointSampler'


class _InheritSampleRate(SpanProcessor):
    """Copy ``SampleRate`` onto child spans, such as SQL queries and templates."""

    def on_start(self, span, parent_context=None):
        parent = trace.get_current_span(parent_context)
        attributes = getattr(parent, 'attributes', None) or {}
        if 'SampleRate' in attributes:
            span.set_attribute('SampleRate', attributes['SampleRate'])


class _Held:
    """The finished spans of one request, and what was decided about them."""

    def __init__(self, root_id):
        self.root_id = root_id
        self.spans = []
        self.keep = None  # None until the root span ends
        self.failed = False


class _TailSampler(SpanProcessor):
    """Hold each request's spans until it finishes, then pass on all or none.

    Failed requests are kept with a ``SampleRate`` of 1. 
    """

    def __init__(self, processor):
        self._processor = processor
        self._open = {}
        self._lock = threading.Lock()

    def on_start(self, span, parent_context=None):
        parent = trace.get_current_span(parent_context).get_span_context()
        with self._lock:
            held = None
            if parent.is_valid and not parent.is_remote:
                held = self._open.get(parent.span_id)
            self._open[span.context.span_id] = held or _Held(span.context.span_id)
        self._processor.on_start(span, parent_context)

    def on_end(self, span):
        span_id = span.context.span_id
        with self._lock:
            held = self._open.pop(span_id, None)
            if held is None:
                ready = [span]
            elif span_id == held.root_id:
                self._decide(held, span)
                ready = held.spans + [span] if held.keep else []
                held.spans = []
            elif held.keep is None:
                if len(held.spans) < _MAX_HELD_SPANS:
                    held.spans.append(span)
                return
            else:
                ready = [span] if held.keep else []
        for finished in ready:
            if held is not None and held.failed:
                finished = _copy_span(finished, attributes={**(finished.attributes or {}), 'SampleRate': 1})
            self._processor.on_end(finished)

    @staticmethod
    def _decide(held, root):
        attributes = root.attributes or {}
        status = attributes.get('http.response.status_code') or attributes.get('http.status_code') or 0
        held.failed = status >= 400 or root.status.status_code == StatusCode.ERROR
        rate = 1 if held.failed else attributes.get('SampleRate', 1)
        bound = TraceIdRatioBased.get_bound_for_rate(1 / rate)
        held.keep = root.context.trace_id & TraceIdRatioBased.TRACE_ID_LIMIT < bound

    def shutdown(self):
        self._processor.shutdown()

    def force_flush(self, timeout_millis=30000):
        return self._processor.force_flush(timeout_millis)


def _copy_span(span, **changes):
    """Return a copy of a finished span with some fields replaced."""
    fields = {name: getattr(span, name) for name in (
        'name', 'context', 'parent', 'resource', 'attributes', 'events', 'links', 'kind', 'status',
        'start_time', 'end_time', 'instrumentation_scope')}
    return ReadableSpan(**{**fields, **changes})


class _ScrubbingExporter(SpanExporter):
    """Remove query strings before spans leave the app. They may carry access tokens and API keys. That wouldn't be fun!
    """

    def __init__(self, exporter):
        self._exporter = exporter

    def export(self, spans):
        return self._exporter.export([self._scrub(span) for span in spans])

    def shutdown(self):
        self._exporter.shutdown()

    def force_flush(self, timeout_millis=30000):
        return self._exporter.force_flush(timeout_millis)

    @staticmethod
    def _scrub(span):
        attributes = dict(span.attributes or {})
        for key in ('http.url', 'url.full', 'http.target'):
            if key in attributes:
                attributes[key] = attributes[key].split('?', 1)[0].split('#', 1)[0]
        attributes.pop('url.query', None)

        def clean(value):
            return _QUERY.sub('', value) if isinstance(value, str) else value

        events = [Event(event.name, {k: clean(v) for k, v in (event.attributes or {}).items()}, event.timestamp)
                  for event in span.events]
        status = span.status
        if status.description:
            status = Status(status.status_code, clean(status.description))
        return _copy_span(span, attributes=attributes, events=events, status=status)


# FIXME: this should go away once everything is using otel, but for now we need to support the old beeline header for beeline apps
#        technically we should not do this, honeycomb says to go configure your apps to use traceparent headers (what otel supports) instead
#        however, if we're touching literally every other app, we may as well migrate them to otel
#        also this is really easy
class _BeelinePropagator(TextMapPropagator):
    """Read and write beeline's trace header.

    This links traces between apps using this module and apps still on beeline.
    The header looks like ``1;trace_id=...,parent_id=...,context=...``.

    Format stolen from
    https://github.com/honeycombio/beeline-python/blob/1e461df45a3fd9dbf285db3f243f23250fe7cf38/beeline/propagation/__init__.py
    """

    HEADER = 'x-honeycomb-trace'

    def extract(self, carrier, context=None, getter=default_getter):
        # A parent already found by an earlier propagator (traceparent) wins.
        if trace.get_current_span(context).get_span_context().is_valid:
            return context
        parent = self._parse(getter.get(carrier, self.HEADER))
        if parent is None:
            return context
        return trace.set_span_in_context(NonRecordingSpan(parent), context)

    def inject(self, carrier, context=None, setter=default_setter):
        current = trace.get_current_span(context).get_span_context()
        if not current.is_valid:
            return
        setter.set(carrier, self.HEADER, '1;trace_id={},parent_id={},context={}'.format(
            trace.format_trace_id(current.trace_id),
            trace.format_span_id(current.span_id),
            base64.b64encode(b'{}').decode()))

    @property
    def fields(self):
        return {self.HEADER}

    @staticmethod
    def _parse(values):
        """Return the SpanContext in the header values, or None if unusable."""
        if not values:
            return None
        try:
            version, data = values[0].split(';', 1)
            if version != '1':
                return None
            fields = dict(pair.split('=', 1) for pair in data.split(','))
            trace_id = int(fields['trace_id'].replace('-', ''), 16) # this change is because some beelines are really really old
            span_id = int(fields['parent_id'].replace('-', '')[-16:], 16)
            parent = SpanContext(trace_id, span_id, is_remote=True,
                                 trace_flags=TraceFlags(TraceFlags.SAMPLED))
        except (KeyError, ValueError):
            return None
        return parent if parent.is_valid else None
