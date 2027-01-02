from setuptools import setup, find_packages

setup(
    name='rws-common',
    version='0.2',
    packages=find_packages(),
    platforms='any',
    install_requires=[
        'Flask',
        'honeycomb-beeline==2.18.0; python_version < "3.10"',
    ],
    extras_require={
        'otel': [
            'opentelemetry-sdk>=1.45',
            'opentelemetry-exporter-otlp-proto-http>=1.45',
            'opentelemetry-exporter-otlp-proto-grpc>=1.42.1',
            'grpcio>=1.80.0',
            'opentelemetry-instrumentation-flask>=0.66b1',
            'opentelemetry-instrumentation-jinja2>=0.66b1',
            'opentelemetry-instrumentation-requests>=0.66b1',
            'opentelemetry-instrumentation-sqlalchemy>=0.66b1',
            'opentelemetry-instrumentation-urllib>=0.66b1',
            'google-auth==2.53.0',
        ],
    },
)
