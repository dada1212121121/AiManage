from setuptools import setup, find_packages

setup(
    name="antigravity-oauth-manager",
    version="3.0.0",
    description="Universal Google Antigravity OAuth Multi-Account Manager & Quota Diagnostics",
    packages=find_packages(),
    include_package_data=True,
    entry_points={
        "console_scripts": [
            "agy=agy.cli:main",
            "agy-oauth=agy.cli:main",
        ],
    },
    python_requires=">=3.8",
)
