#!/usr/bin/env python3

from collections import namedtuple
import argparse
import subprocess
import sys
import os
import re
import time
import datetime
import functools
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import yaml
import attr

@attr.s(frozen=True)
class Config(object):
	LUCEE_MINOR = attr.ib()
	LUCEE_SERVER = attr.ib()
	LUCEE_VARIANT = attr.ib()
	TOMCAT_VERSION = attr.ib()
	TOMCAT_JAVA_VERSION = attr.ib()
	TOMCAT_BASE_IMAGE = attr.ib()

def flatten(lst):
	return [x for y in lst for x in y]

def is_release_build(ver):
	# builds with REBUILD_DATE should not apply plain tags
	# because they are typically older builds, not the latest
	if os.getenv('REBUILD_DATE', '') != '':
		return False

	# release builds are a version number string only
	# non-release builds contain a build type suffix such as -BETA/-RC/-SNAPSHOT
	return re.sub(r"^\d+\.\d+\.\d+\.\d+(.*)$", r"\1", ver) == ""

def get_minor_version(ver):
	return re.sub(r"^(\d+\.\d+).*", r"\1", ver)

# LDEV-6536 cdn.lucee.org is retired in March 2027, so the jars come from Maven:
# releases from Maven Central, snapshots from the Sonatype Central snapshots repo
# (the snapshot file name is timestamped, so it has to be resolved via maven-metadata.xml).
# Central can take a while after a release is published, so we wait for the jar.
# Until the CDN is retired, the CDN copy is used if the jar is not on Maven yet.
SNAP_REPO = "https://central.sonatype.com/repository/maven-snapshots/org/lucee/lucee"
RELEASE_REPO = "https://repo1.maven.org/maven2/org/lucee/lucee"
CDN_RETIRED = datetime.datetime(2027, 3, 1, tzinfo=datetime.timezone.utc)

# LDEV-7219 from Lucee 9 on there is only one jar (no light and zero jar), it bundles no extensions
def has_single_jar(ver):
	return int(ver.split(".")[0]) >= 9

def jar_classifier(variant):
	return {"-light": "light", "-zero": "zero"}.get(variant, "")

# Some hosts (CDNs, Maven mirrors) refuse the default "Python-urllib" User-Agent with a 403, so identify the build explicitly.
USER_AGENT = "lucee-dockerfiles-build"

def http_ok(url, method="HEAD"):
	try:
		with urllib.request.urlopen(urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT}), timeout=60) as response:
			return response.read() if method == "GET" else response.status == 200
	except urllib.error.HTTPError as error:
		if error.code == 404:
			return None
		raise

def maven_jar_url(ver, classifier):
	suffix = f"-{classifier}" if classifier else ""
	if not ver.endswith("-SNAPSHOT"):
		url = f"{RELEASE_REPO}/{ver}/lucee-{ver}{suffix}.jar"
		return url if http_ok(url) else None
	meta = http_ok(f"{SNAP_REPO}/{ver}/maven-metadata.xml", "GET")
	if not meta:
		return None
	for snapshot_version in ET.fromstring(meta).findall('./versioning/snapshotVersions/snapshotVersion'):
		if snapshot_version.findtext('extension') == 'jar' and (snapshot_version.findtext('classifier') or "") == classifier:
			return f"{SNAP_REPO}/{ver}/lucee-{snapshot_version.findtext('value')}{suffix}.jar"
	return None

# LDEV-6710 from 7.1 on, the jars of a (non-snapshot) build are attached to the GitHub Release,
# which is published right away, so they are taken from there first; Maven stays the fallback.
# 6.2 / 7.0 and snapshots keep using Maven (and the CDN) as before.
# The release tag is the version without qualifier (7.1.2.184-RC -> 7.1.2.184); releases that were
# backfilled before that convention use the full version as tag, so that is tried second.
GITHUB_RELEASES = "https://github.com/lucee/Lucee/releases/download"

def uses_github_release(ver):
	match = re.match(r"^(\d+)\.(\d+)\.\d+\.\d+", ver)
	if not match or ver.endswith("-SNAPSHOT"):
		return False
	return (int(match.group(1)), int(match.group(2))) >= (7, 1)

def github_jar_urls(ver, variant):
	if not uses_github_release(ver):
		return []
	name = {"-light": "lucee-light", "-zero": "lucee-zero"}.get(variant, "lucee")
	tags = [re.sub(r"-.*$", "", ver)]
	if tags[0] != ver:
		tags.append(ver)
	return [f"{GITHUB_RELEASES}/{tag}/{name}-{ver}.jar" for tag in tags]

def github_jar_url(ver, variant):
	for url in github_jar_urls(ver, variant):
		try:
			if http_ok(url):
				return url
		except Exception as error:
			print(f"error looking up {url}: {error}")
	return None

def cdn_jar_url(ver, variant):
	if variant == '-light':
		return f"https://cdn.lucee.org/lucee-light-{ver}.jar"
	elif variant == '-zero':
		return f"https://cdn.lucee.org/lucee-zero-{ver}.jar"
	else:
		return f"https://cdn.lucee.org/lucee-{ver}.jar"

@functools.lru_cache(maxsize=None)
def get_jar_url(ver, variant):
	if has_single_jar(ver):
		variant = ''
	classifier = jar_classifier(variant)
	wait_minutes = int(os.getenv('LUCEE_JAR_WAIT_MINUTES', '90'))
	deadline = time.time() + wait_minutes * 60
	while True:
		url = github_jar_url(ver, variant)
		if url:
			print(f"using {url}")
			return url
		try:
			url = maven_jar_url(ver, classifier)
		except Exception as error:
			print(f"error looking up the {ver}{variant} jar on Maven: {error}")
			url = None
		if url:
			print(f"using {url}")
			return url
		if datetime.datetime.now(datetime.timezone.utc) < CDN_RETIRED:
			url = cdn_jar_url(ver, variant)
			if http_ok(url):
				print(f"{ver}{variant} is not on Maven yet, using {url}")
				return url
		if time.time() > deadline:
			sys.exit(f"the {ver}{variant} jar did not show up within {wait_minutes} minutes")
		print(f"waiting for the {ver}{variant} jar to show up ...")
		time.sleep(60)

def run(cmd):
	return subprocess.run(cmd, check=True, universal_newlines=True)

def tomcat(config):
	return f"tomcat{config.TOMCAT_VERSION}-{config.TOMCAT_JAVA_VERSION}{config.TOMCAT_BASE_IMAGE}"

def rebuild_tag():
	if os.getenv('REBUILD_DATE', '') == '':
		return f""
	
	return f"-{os.getenv('REBUILD_DATE')}"


def discover_images():
	LUCEE_MINORS = os.getenv('LUCEE_MINOR').split(',')
	LUCEE_SERVERS = os.getenv('LUCEE_SERVER').split(',')
	LUCEE_VARIANTS = os.getenv('LUCEE_VARIANTS').split(',')
	TOMCAT_VERSION = os.getenv('TOMCAT_VERSION')
	TOMCAT_JAVA_VERSION = os.getenv('TOMCAT_JAVA_VERSION')
	TOMCAT_BASE_IMAGE = os.getenv('TOMCAT_BASE_IMAGE')

	for LUCEE_MINOR in LUCEE_MINORS:
		for LUCEE_SERVER in LUCEE_SERVERS:
			for LUCEE_VARIANT in LUCEE_VARIANTS:
				# LDEV-7219 there is no zero image from Lucee 9 on
				if LUCEE_VARIANT == '-zero' and has_single_jar(LUCEE_MINOR):
					continue
				yield Config(
					LUCEE_MINOR=LUCEE_MINOR,
					LUCEE_SERVER=LUCEE_SERVER,
					LUCEE_VARIANT=LUCEE_VARIANT,
					TOMCAT_VERSION=TOMCAT_VERSION,
					TOMCAT_JAVA_VERSION=TOMCAT_JAVA_VERSION,
					TOMCAT_BASE_IMAGE=TOMCAT_BASE_IMAGE,
				)


def find_tags_for_image(config, default_tomcat, tags):
	yield f"{os.getenv('LUCEE_VERSION')}{config.LUCEE_VARIANT}{config.LUCEE_SERVER}-{tomcat(config)}{rebuild_tag()}"

	is_default_tomcat = \
		config.TOMCAT_JAVA_VERSION == default_tomcat['TOMCAT_JAVA_VERSION'] and \
		config.TOMCAT_VERSION == default_tomcat['TOMCAT_VERSION'] and \
		config.TOMCAT_BASE_IMAGE == default_tomcat['TOMCAT_BASE_IMAGE'] and \
		os.getenv('REBUILD_DATE', '') == ''

	if is_default_tomcat:
		yield f"{os.getenv('LUCEE_VERSION')}{config.LUCEE_VARIANT}{config.LUCEE_SERVER}"

	config_dict = attr.asdict(config)

	# only apply plain tags to release builds (exclude plain tags for non-release builds)
	if is_release_build(os.getenv('LUCEE_VERSION')):
		yield from [
			tag_name
			for tag_name, tag_requirements in tags.items()
			if all([config_dict[key] == tag_requirements[key] for key in set(config_dict.keys())])
		]


def config_to_build_args(config, namespace, image_name, arch_suffix=''):
	if config.LUCEE_SERVER == '':
		build_args = {**attr.asdict(config), 'LUCEE_VERSION': os.getenv('LUCEE_VERSION'), 'LUCEE_MINOR': config.LUCEE_MINOR, 'LUCEE_JAR_URL': get_jar_url(os.getenv('LUCEE_VERSION'), config.LUCEE_VARIANT)}
		# LDEV-7219 the full image bundles the extensions when it is built, the light image has none
		if config.LUCEE_VARIANT == '' and has_single_jar(config.LUCEE_MINOR):
			build_args['LUCEE_BUNDLE_EXTENSIONS'] = 'true'
	elif config.LUCEE_SERVER == '-nginx':
		build_args = {'LUCEE_IMAGE': f"{namespace}/{image_name}:{os.getenv('LUCEE_VERSION')}{config.LUCEE_VARIANT}-{tomcat(config)}{rebuild_tag()}{arch_suffix}"}
	else:
		build_args = {}

	for key, value in build_args.items():
		yield from ['--build-arg', f"{key}={value}"]


def pick_dockerfile(config):
	if config.LUCEE_SERVER == '-nginx':
		return './Dockerfile.nginx'
	else:
		return './Dockerfile'


def main():
	parser = argparse.ArgumentParser(description='Start the build process.')
	parser.add_argument('version', nargs='?', default=os.getenv('LUCEE_VERSION'),
						help='the version string to build (default: $LUCEE_VERSION)')
	parser.add_argument('--no-build', dest='build', action='store_false', default=True,
						help='do not run the build')
	parser.add_argument('--no-cache', dest='cache', action='store_false', default=True,
						help='do not use the cache when building')
	parser.add_argument('--no-push', dest='push', action='store_false', default=True,
						help='do not push the tags')
	parser.add_argument('--list-tags', action='store_true', default=False,
						help='only list the tags that would be generated')
	parser.add_argument('--buildx-platform', dest='platform', action='store', default='linux/amd64,linux/arm64',
						help='the target platform(s) to build, e.g. linux/amd64,linux/arm64')
	parser.add_argument('--buildx-load', dest='load', action='store_true', default=False,
						help='load the image into Docker from the builder')
	parser.add_argument('--arch-suffix', dest='arch_suffix', action='store', default='',
						help='suffix to append to tags for arch-specific builds (e.g. -amd64, -arm64)')
	parser.add_argument('--create-manifests', dest='create_manifests', action='store_true', default=False,
						help='create and push multi-arch manifests instead of building images')
	args = parser.parse_args()

	if args.list_tags:
		args.push = False
		args.build = False

	if args.create_manifests:
		args.push = False
		args.build = False

	if os.getenv('LUCEE_TARGETPLATFORM', None):
		args.platform = os.getenv('LUCEE_TARGETPLATFORM', 'linux/amd64,linux/arm64')

	if args.load:
		args.push = False
		if ',' in args.platform:
			sys.exit("A single target platform must be specified when using load")


	if args.version == None:
		print("version argument missing or $LUCEE_VERSION not set")
		sys.exit(1)

	if os.getenv('SKIP_SNAPSHOTS', None):
		if "SNAPSHOT" in args.version:
			print("skipping SNAPSHOT build this run because SKIP_SNAPSHOTS env was set")
			sys.exit(0)


	with open('./matrix.yaml') as matrix_file:
		matrix = yaml.safe_load(matrix_file)

	is_master_build = os.getenv('DRY_RUN', 'false') != 'true'
	if os.getenv('CI', None):
		print('will we deploy:', 'yes' if is_master_build and args.push else 'no')

	namespace = matrix['config']['docker_hub_namespace']
	image_name = matrix['config']['docker_hub_image']

	for config in discover_images():
		if config.LUCEE_MINOR == get_minor_version(os.getenv('LUCEE_VERSION')):
			docker_args = ["--pull"]
			if args.load:
				# don't try to pull images from the registry when using buildx load
				docker_args = []
			if not is_master_build and config.LUCEE_SERVER == '-nginx':
				# in dry runs, skip nginx builds - base image isn't in registry for FROM to resolve
				print(f'dry run: skipping nginx build (base image not available)')
				continue

			if args.cache == False:
				docker_args.append("--no-cache")

			build_args = list(config_to_build_args(config, namespace=namespace, image_name=image_name, arch_suffix=args.arch_suffix))
			dockerfile = pick_dockerfile(config)

			tags = list(find_tags_for_image(config, default_tomcat=matrix['tags'][config.LUCEE_MINOR], tags=matrix['tags']))

			if args.list_tags:
				print(", ".join(tags))
				continue

			if args.create_manifests:
				# Create and push multi-arch manifests using buildx imagetools
				# imagetools can combine manifest lists (images with attestations)
				for tag in tags:
					manifest_tag = f"{namespace}/{image_name}:{tag}"
					amd64_tag = f"{namespace}/{image_name}:{tag}-amd64"
					arm64_tag = f"{namespace}/{image_name}:{tag}-arm64"

					if is_master_build:
						print(f'creating manifest {manifest_tag}')
						imagetools_cmd = [
							"docker", "buildx", "imagetools", "create",
							"-t", manifest_tag,
							amd64_tag,
							arm64_tag,
						]
						print(' '.join(imagetools_cmd))
						run(imagetools_cmd)

						if os.getenv('GITHUB_STEP_SUMMARY', None):
							with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as fh:
								print(f'created manifest {manifest_tag}', file=fh)
					else:
						print(f'dry run: would create manifest {manifest_tag} from {amd64_tag} and {arm64_tag}')
				continue

			# Apply arch suffix to tags if specified
			plain_tags = [f"{namespace}/{image_name}:{tag}{args.arch_suffix}" for tag in tags]
			tag_args = flatten([["-t", tag] for tag in plain_tags])

			buildx_args = []
			if args.load:
				buildx_args = [f"--load"]

			if is_master_build and args.push:
				buildx_args = ["--push"]
				print('pushing', plain_tags)
				if os.getenv('GITHUB_STEP_SUMMARY', None):
					with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as fh:
						print('pushing', plain_tags, file=fh)
			else:
				print('not a master build; skipping deployment of', plain_tags)
				if os.getenv('GITHUB_STEP_SUMMARY', None):
					with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as fh:
						print('not a master build; skipping deployment of', plain_tags, file=fh)

			command = [
				"docker", "buildx", "build", *docker_args,
				*build_args,
				"--platform", args.platform,
				*buildx_args,
				"-f", dockerfile,
				*tag_args,
				".",
			]

			print(' '.join(command))

			if args.build:
				run(command)
		else:
			print('mismatch of LUCEE_MINOR and LUCEE_VERSION: [', config.LUCEE_MINOR, '/', os.getenv('LUCEE_VERSION'), ']')


if __name__ == '__main__':
	main()
