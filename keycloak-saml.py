#!/usr/bin/env python3
"""Create (or update) a "saml-active" Keycloak identity provider from the existing "saml" one.

The existing "saml" identity provider is copied (all of its settings, and by default its
mappers) to a new provider "saml-active", the settings that identify a real SAML IdP are
overwritten with the values given on the command line, and "saml-active" is enabled.

Settings that must come from the real IdP:
  * Single Sign-On Service URL  (--sso-url, required)     -> config.singleSignOnServiceUrl
  * IdP entity ID / issuer      (--idp-entity-id)         -> config.idpEntityId
  * IdP signing certificate     (--signing-certificate)   -> config.signingCertificate,
        base64 X.509 (a PEM file or bare base64 is accepted); also sets validateSignature=true
  * Single Logout Service URL   (--slo-url, optional)     -> config.singleLogoutServiceUrl
  * NameID policy format        (--name-id-format, optional) -> config.nameIDPolicyFormat
Alternatively --metadata-url asks Keycloak to read the IdP's metadata document and fill in
the SSO URL, entity ID, signing certificate, SLO URL and NameID format; explicit flags
override whatever the metadata supplies. (Keycloak itself must be able to reach the URL.)

Everything else (the SP entity ID, binding types, signing options, attribute mappers, ...)
is inherited from "saml". The source "saml" provider is then disabled (--keep-source-enabled
leaves it as is). Give the IdP administrator the new SP metadata from
<keycloak>/realms/<realm>/broker/saml-active/endpoint/descriptor.

Admin credentials come from the Kubernetes secret "keycloak-http" (keys "username",
"password") in namespace "domino-platform". --dry-run defaults to true; pass
"--dry-run false" to apply changes.

Example:
    python3 keycloak-saml.py \\
        --sso-url https://idp.example.com/sso/saml \\
        --idp-entity-id https://idp.example.com/metadata \\
        --signing-certificate idp-signing.pem \\
        --dry-run false
"""

import argparse
import base64
import json
import logging
import re
import sys

logger = logging.getLogger("keycloak-saml")

DOMINO_CRD_GROUP = "operator.domino.ai"
DOMINO_CRD_VERSION = "v1beta1"
DOMINO_CRD_PLURAL = "dominos"
DOMINO_CRD_NAME = "domino"
DOMINO_CRD_NAMESPACE = "domino-operator"

# Keys the import-config endpoint returns that we take from IdP metadata.
METADATA_KEYS = (
    "singleSignOnServiceUrl",
    "idpEntityId",
    "signingCertificate",
    "singleLogoutServiceUrl",
    "nameIDPolicyFormat",
)


def str_to_bool(value: str) -> bool:
    if value.lower() in ("true", "1", "yes"):
        return True
    if value.lower() in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError(f"Expected a boolean value (true/false), got '{value}'.")


def parse_args():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    g = p.add_argument_group("SAML IdP information")
    g.add_argument("--metadata-url", help="URL of the IdP's SAML metadata document; "
                   "Keycloak imports the settings below from it.")
    g.add_argument("--sso-url", help="IdP Single Sign-On Service URL "
                   "(required unless --metadata-url supplies it).")
    g.add_argument("--idp-entity-id", help="IdP entity ID / issuer.")
    g.add_argument("--signing-certificate",
                   help="IdP signing certificate: path to a PEM/base64 file, or the "
                   "base64 text itself.")
    g.add_argument("--slo-url", help="IdP Single Logout Service URL (optional).")
    g.add_argument("--name-id-format", help="NameID policy format, e.g. "
                   "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress (optional).")
    g.add_argument("--no-validate-signature", action="store_true",
                   help="Do not enable signature validation (not recommended).")

    p.add_argument("--source-alias", default="saml", help="Provider to copy (default: %(default)s).")
    p.add_argument("--target-alias", default="saml-active",
                   help="Provider to create/update (default: %(default)s).")
    p.add_argument("--no-copy-mappers", action="store_true",
                   help="Do not copy the source provider's mappers to the target.")
    p.add_argument("--keep-source-enabled", action="store_true",
                   help="Do not disable the source provider afterwards.")
    p.add_argument("--keycloak-url", help="Keycloak base URL; derived from the 'domino' CRD "
                   "in namespace domino-operator when omitted.")
    p.add_argument("--realm", default="DominoRealm", help="Realm (default: %(default)s).")
    p.add_argument("--auth-realm", default="master",
                   help="Realm to authenticate the admin user against (default: %(default)s).")
    p.add_argument("--client-id", default="admin-cli", help="Admin login client (default: %(default)s).")
    p.add_argument("--secret-name", default="keycloak-http",
                   help="Kubernetes secret with admin credentials (default: %(default)s).")
    p.add_argument("--namespace", default="domino-platform",
                   help="Namespace of that secret (default: %(default)s).")
    p.add_argument("--insecure", action="store_true", help="Disable TLS verification to Keycloak.")
    p.add_argument("--dry-run", type=str_to_bool, nargs="?", const=True, default=True,
                   metavar="true|false",
                   help="Log what would change only (default: true); '--dry-run false' applies.")
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging.")
    args = p.parse_args()
    if not args.metadata_url and not args.sso_url:
        p.error("--sso-url is required unless --metadata-url is given")
    if not args.metadata_url and not args.signing_certificate and not args.no_validate_signature:
        p.error("--signing-certificate is required (or pass --no-validate-signature)")
    if args.source_alias == args.target_alias:
        p.error("--source-alias and --target-alias must differ")
    return args


def load_kube():
    from kubernetes import config as kube_config
    from kubernetes.config.config_exception import ConfigException

    try:
        kube_config.load_incluster_config()
    except ConfigException:
        kube_config.load_kube_config()


def discover_keycloak_url():
    import yaml
    from kubernetes import client

    load_kube()
    obj = client.CustomObjectsApi().get_namespaced_custom_object(
        group=DOMINO_CRD_GROUP, version=DOMINO_CRD_VERSION, namespace=DOMINO_CRD_NAMESPACE,
        plural=DOMINO_CRD_PLURAL, name=DOMINO_CRD_NAME,
    )
    hostname = yaml.safe_load(obj["spec"]["config"])["hostname"]
    return f"https://{hostname}/auth/"


def load_keycloak_credentials(namespace: str, secret_name: str):
    from kubernetes import client

    load_kube()
    secret = client.CoreV1Api().read_namespaced_secret(secret_name, namespace)
    try:
        return (base64.b64decode(secret.data["username"]).decode("utf-8"),
                base64.b64decode(secret.data["password"]).decode("utf-8"))
    except KeyError as exc:
        raise RuntimeError(
            f"Secret '{secret_name}' in namespace '{namespace}' is missing key {exc}"
        ) from exc


def build_keycloak_admin(args, username: str, password: str):
    from keycloak import KeycloakAdmin

    return KeycloakAdmin(
        server_url=args.keycloak_url, username=username, password=password,
        realm_name=args.realm, user_realm_name=args.auth_realm,
        client_id=args.client_id, verify=not args.insecure,
    )


def read_certificate(value: str) -> str:
    """Return bare base64 certificate text from a PEM/base64 file path or literal."""
    try:
        with open(value, encoding="utf-8") as fh:
            value = fh.read()
    except OSError:
        pass
    value = re.sub(r"-----(BEGIN|END) CERTIFICATE-----", "", value)
    cert = re.sub(r"\s+", "", value)
    try:
        base64.b64decode(cert, validate=True)
    except ValueError as exc:
        raise ValueError("--signing-certificate is not valid base64/PEM certificate text") from exc
    if not cert:
        raise ValueError("--signing-certificate is empty")
    return cert


def build_target(source: dict, idp_settings: dict, target_alias: str) -> dict:
    target = {k: v for k, v in source.items() if k not in ("internalId",)}
    target["alias"] = target_alias
    target["enabled"] = True
    target["config"] = {**(source.get("config") or {}), **idp_settings}
    if source.get("displayName"):
        target["displayName"] = source["displayName"]
    return target


def main():
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.dry_run:
        logger.info("DRY-RUN (default): no changes will be made. Pass '--dry-run false' to apply.")

    if not args.keycloak_url:
        try:
            args.keycloak_url = discover_keycloak_url()
        except Exception:
            logger.exception("Could not derive the Keycloak URL from the '%s' CRD; "
                             "pass --keycloak-url.", DOMINO_CRD_NAME)
            sys.exit(1)
        logger.info("Using derived Keycloak URL: %s", args.keycloak_url)

    logger.info("Fetching Keycloak admin credentials from secret '%s' in namespace '%s'.",
                args.secret_name, args.namespace)
    username, password = load_keycloak_credentials(args.namespace, args.secret_name)
    admin = build_keycloak_admin(args, username, password)

    # Collect the IdP-specific settings: metadata first, explicit flags override.
    settings = {}
    if args.metadata_url:
        imported = admin.connection.raw_post(
            f"admin/realms/{args.realm}/identity-provider/import-config",
            data=json.dumps({"providerId": "saml", "fromUrl": args.metadata_url}),
        )
        if imported.status_code != 200:
            logger.error("Keycloak could not import metadata from %s: %s %s",
                         args.metadata_url, imported.status_code, imported.text)
            sys.exit(1)
        body = imported.json()
        settings.update({k: body[k] for k in METADATA_KEYS if body.get(k)})
        logger.info("Imported from metadata: %s", sorted(settings))
    for key, value in (("singleSignOnServiceUrl", args.sso_url),
                       ("idpEntityId", args.idp_entity_id),
                       ("singleLogoutServiceUrl", args.slo_url),
                       ("nameIDPolicyFormat", args.name_id_format)):
        if value:
            settings[key] = value
    if args.signing_certificate:
        settings["signingCertificate"] = read_certificate(args.signing_certificate)
    if not settings.get("singleSignOnServiceUrl"):
        logger.error("No Single Sign-On Service URL available (not in metadata or --sso-url).")
        sys.exit(1)
    if not args.no_validate_signature:
        if not settings.get("signingCertificate"):
            logger.error("No signing certificate available (not in metadata or "
                         "--signing-certificate); pass --no-validate-signature to skip.")
            sys.exit(1)
        settings["validateSignature"] = "true"

    source = admin.get_idp(args.source_alias)  # raises if it does not exist
    target = build_target(source, settings, args.target_alias)
    shown = {k: ("<certificate>" if k == "signingCertificate" else v) for k, v in settings.items()}
    logger.info("Target '%s' = copy of '%s' with: %s", args.target_alias, args.source_alias, shown)

    exists = any(i.get("alias") == args.target_alias for i in admin.get_idps())
    logger.info("%s identity provider '%s' (enabled).",
                ("[dry-run] Would update" if exists else "[dry-run] Would create") if args.dry_run
                else ("Updating" if exists else "Creating"), args.target_alias)
    if not args.dry_run:
        if exists:
            admin.update_idp(args.target_alias, target)
        else:
            admin.create_idp(target)

    if not args.no_copy_mappers:
        existing = {m["name"] for m in admin.get_idp_mappers(args.target_alias)} if exists else set()
        for mapper in admin.get_idp_mappers(args.source_alias):
            if mapper["name"] in existing:
                logger.info("Mapper '%s' already on '%s', skipping.", mapper["name"], args.target_alias)
                continue
            payload = {k: v for k, v in mapper.items() if k != "id"}
            payload["identityProviderAlias"] = args.target_alias
            logger.info("%s mapper '%s'.", "[dry-run] Would copy" if args.dry_run else "Copying",
                        mapper["name"])
            if not args.dry_run:
                admin.add_mapper_to_idp(args.target_alias, payload)

    if not args.keep_source_enabled:
        if not source.get("enabled", True):
            logger.info("Source '%s' is already disabled.", args.source_alias)
        else:
            logger.info("%s identity provider '%s'.",
                        "[dry-run] Would disable" if args.dry_run else "Disabling", args.source_alias)
            if not args.dry_run:
                admin.update_idp(args.source_alias, {**source, "enabled": False})

    if args.dry_run:
        logger.info("Dry-run complete. No changes were made.")
    else:
        logger.info("Done. '%s' is enabled. SP metadata for the IdP: "
                    "%s/realms/%s/broker/%s/endpoint/descriptor",
                    args.target_alias, args.keycloak_url.rstrip("/"), args.realm, args.target_alias)


if __name__ == "__main__":
    main()
