import argparse
import base64
import gzip
import json
import os
import tempfile
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

if __package__:
    from . import origin_tls as tls
    from . import origin_tls_bootstrap as bootstrap
else:
    import origin_tls as tls
    import origin_tls_bootstrap as bootstrap

_SETTINGS = patch.dict(os.environ, {"USNM_TLS_VAULT": "tls-vault-test",
                                    "USNM_OPERATOR_VAULT": "operator-vault-test"})


def setUpModule():
    """The scripts have no built-in vault names: the tests set them."""
    _SETTINGS.start()


def tearDownModule():
    _SETTINGS.stop()


class VaultSettingTests(unittest.TestCase):
    def test_missing_vault_names_the_flag_and_variable(self):
        with patch.dict(os.environ):
            os.environ.pop("USNM_TLS_VAULT")
            with self.assertRaisesRegex(RuntimeError, "--vault.*USNM_TLS_VAULT"):
                tls.vault()
            with self.assertRaisesRegex(RuntimeError, "--vault.*USNM_TLS_VAULT"):
                tls.secret("anything")

    def test_missing_operator_vault_names_the_flag_and_variable(self):
        with patch.dict(os.environ):
            os.environ["USNM_OPERATOR_VAULT"] = " "
            with self.assertRaisesRegex(RuntimeError, "--operator-vault.*USNM_OPERATOR_VAULT"):
                tls.operator_vault()

    def test_names_outside_the_vault_name_syntax_are_rejected(self):
        for bad in ("attacker.example/", "a.b", "ab", "x" * 25, "1abc", "abc-", "a--bc",
                    "abc/def", "abc?x=1", "abc@evil"):
            with self.subTest(bad=bad), patch.dict(os.environ, {"USNM_TLS_VAULT": bad,
                                                                "USNM_OPERATOR_VAULT": bad}):
                with self.assertRaisesRegex(RuntimeError, "not a Key Vault name"):
                    tls.vault()
                with self.assertRaisesRegex(RuntimeError, "not a Key Vault name"):
                    tls.operator_vault()
        with patch.dict(os.environ, {"USNM_TLS_VAULT": "usnmtlskvprodffapzy"}):
            self.assertEqual(tls.vault(), "usnmtlskvprodffapzy")

    def test_empty_flag_does_not_fall_back_to_the_environment(self):
        parser = argparse.ArgumentParser()
        tls.add_vault_flags(parser, operator=True)
        with patch.dict(os.environ):
            tls.apply_vault_flags(parser.parse_args(["--vault", "", "--operator-vault", ""]))
            with self.assertRaisesRegex(RuntimeError, "USNM_TLS_VAULT"):
                tls.vault()
            with self.assertRaisesRegex(RuntimeError, "USNM_OPERATOR_VAULT"):
                tls.operator_vault()

    def test_rotation_requires_operator_vault_even_with_boinc_lan(self):
        with patch.dict(os.environ), patch.object(bootstrap, "rotate_dns_token") as rotate:
            os.environ.pop("USNM_OPERATOR_VAULT")
            with self.assertRaisesRegex(RuntimeError, "USNM_OPERATOR_VAULT"):
                bootstrap.main(["--boinc-lan", "--rotate-dns-token"])
            rotate.assert_not_called()

    def test_existing_vault_without_the_marker_is_refused_unless_adopted(self):
        with patch.object(bootstrap, "az", return_value=b'"operator"') as azure, \
                patch.object(tls, "azure_token", return_value="management-token"), \
                patch.object(tls, "request", return_value={"tags": {"team": "other"}}) as request:
            with self.assertRaisesRegex(RuntimeError, "--adopt-existing-vault"):
                bootstrap.provision_vault()
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET"])
        officer = {"roleDefinitionId": "/x/b86a8fe4-44ce-4948-aee5-eccb2c155cd7"}
        with patch.object(bootstrap, "az", side_effect=[b'"operator"', json.dumps([officer]).encode()]), \
                patch.object(tls, "azure_token", return_value="management-token"), \
                patch.object(tls, "request", return_value={}) as request:
            bootstrap.provision_vault(adopt=True)
        patch_call = request.call_args_list[-1]
        self.assertEqual(patch_call.args[0], "PATCH")
        self.assertEqual(patch_call.args[3]["tags"], bootstrap.VAULT_MARK)

    def test_extra_existing_tags_survive_the_tag_patch(self):
        officer = {"roleDefinitionId": "/x/b86a8fe4-44ce-4948-aee5-eccb2c155cd7"}
        for adopt, existing in ((False, {**bootstrap.VAULT_MARK, "team": "ops"}), (True, {"team": "ops"})):
            with self.subTest(adopt=adopt), \
                    patch.object(bootstrap, "az", side_effect=[b'"operator"', json.dumps([officer]).encode()]), \
                    patch.object(tls, "azure_token", return_value="management-token"), \
                    patch.object(tls, "request", return_value={"tags": existing}) as request:
                bootstrap.provision_vault(adopt=adopt)
            self.assertEqual(request.call_args_list[-1].args[3]["tags"],
                             {**bootstrap.VAULT_MARK, "team": "ops"})

    def test_main_passes_adopt_flag(self):
        with patch.object(bootstrap, "provision_vault") as provision, \
                patch.object(bootstrap, "bootstrap_credentials"), \
                patch.object(bootstrap, "bootstrap_boinc_lan"):
            bootstrap.main(["--adopt-existing-vault"])
        provision.assert_called_once_with(adopt=True)

    def test_flag_is_copied_to_the_environment_for_certbot_hooks(self):
        parser = argparse.ArgumentParser()
        tls.add_vault_flags(parser, operator=True)
        with patch.dict(os.environ):
            tls.apply_vault_flags(parser.parse_args(["--vault", "abc", "--operator-vault", "def"]))
            self.assertEqual((os.environ["USNM_TLS_VAULT"], os.environ["USNM_OPERATOR_VAULT"]), ("abc", "def"))
            self.assertEqual((tls.vault(), tls.operator_vault()), ("abc", "def"))

    def test_main_fails_before_acting_without_a_vault(self):
        with patch.dict(os.environ), patch.object(sys, "argv", ["origin_tls.py", "renew"]), \
                patch.object(tls, "renew") as renew:
            os.environ.pop("USNM_TLS_VAULT")
            with self.assertRaises(RuntimeError):
                tls.main()
            renew.assert_not_called()

    def test_bootstrap_requires_operator_vault_except_boinc_lan(self):
        with patch.dict(os.environ), patch.object(bootstrap, "bootstrap_boinc_lan") as lan:
            os.environ.pop("USNM_OPERATOR_VAULT")
            with self.assertRaisesRegex(RuntimeError, "USNM_OPERATOR_VAULT"):
                bootstrap.main([])
            bootstrap.main(["--boinc-lan"])
            lan.assert_called_once()


class OriginTlsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="origin-tls-test-"))
        self.addCleanup(shutil.rmtree, self.root)

    def test_state_roundtrip_preserves_account_and_private_key(self):
        account = self.root / "accounts/acme.example/directory/account"
        account.mkdir(parents=True)
        (account / "private_key.json").write_text('{"private":"account-key"}')
        pem = self.root / "live/usnm-origin"
        pem.mkdir(parents=True)
        for name in ("cert.pem", "chain.pem", "fullchain.pem", "privkey.pem"):
            (pem / name).write_text(name + "-contents")
        restored = self.root / "restored"
        actual = tls.state_restore(tls.state_encode(self.root), restored)
        self.assertEqual((actual / "privkey.pem").read_text(), "privkey.pem-contents")
        self.assertEqual((restored / "accounts/acme.example/directory/account/private_key.json")
                         .stat().st_mode & 0o777, 0o600)

    def test_state_rejects_traversal(self):
        files = {"pem/" + name: "" for name in
                 ("cert.pem", "chain.pem", "fullchain.pem", "privkey.pem")}
        files["accounts/../../escape"] = "private"
        value = base64.b64encode(gzip.compress(json.dumps(files).encode())).decode()
        with self.assertRaises(ValueError):
            tls.state_restore(value, self.root)
        self.assertFalse((self.root.parent / "escape").exists())

    def test_cleanup_deletes_only_matching_challenge_not_other_txt(self):
        with patch.dict(os.environ, CERTBOT_DOMAIN="usnewsmap.com",
                        CERTBOT_VALIDATION="challenge"), patch.object(tls, "cloudflare") as cf:
            cf.return_value = [
                {"id": "ours", "content": "challenge"},
                {"id": "other", "content": "different-challenge"},
            ]
            tls.challenge(cleanup=True)
            self.assertEqual(cf.call_count, 2)
            self.assertEqual(cf.call_args.args,
                             ("DELETE", f"zones/{tls.ZONE}/dns_records/ours"))

    def test_hook_rejects_unexpected_domain_before_reading_token(self):
        with patch.dict(os.environ, CERTBOT_DOMAIN="attacker.example",
                        CERTBOT_VALIDATION="challenge"), patch.object(tls, "cloudflare") as cf:
            with self.assertRaises(ValueError):
                tls.challenge()
            cf.assert_not_called()

    def test_binding_preserves_unrelated_hostname_and_patches_no_app_settings(self):
        domains = [{"name": host, "certificateId": "old"} for host in tls.HOSTS]
        domains.append({"name": "other.usnewsmap.com", "certificateId": "other"})
        app = {"properties": {"configuration": {"ingress": {"customDomains": domains},
                                               "secrets": [{"value": "do-not-replay"}]}}}
        with patch.object(tls, "arm", side_effect=[app, {}, app]) as arm:
            tls.bind()
            body = arm.call_args_list[1].args[2]
            config = body["properties"]["configuration"]
            self.assertEqual(set(config), {"ingress"})
            updated = config["ingress"]["customDomains"]
            self.assertEqual(updated[-1]["certificateId"], "other")
            self.assertTrue(all(item["certificateId"] == tls.CERTIFICATE for item in updated[:3]))

    def test_expiring_dns_token_fails_with_rotation_instruction(self):
        with patch.object(tls, "azure_token", return_value="not-real"), \
                patch.object(tls, "request", return_value={
                    "value": "not-real", "attributes": {"exp": 1},
                }):
            with self.assertRaisesRegex(RuntimeError, "origin_tls_bootstrap"):
                tls.secret(tls.TOKEN_SECRET)

    def test_failed_state_write_never_uploads_or_leaves_private_workdir(self):
        previous = Path.cwd()
        os.chdir(self.root)
        try:
            with patch.object(tls, "secret", side_effect=[
                    "dns-token", None, RuntimeError("denied"),
            ]), \
                    patch.object(tls.subprocess, "run"), \
                    patch.object(tls, "certificate_current", return_value=True), \
                    patch.object(tls, "state_encode", return_value="private-state"), \
                    patch.object(tls, "upload") as upload:
                with self.assertRaisesRegex(RuntimeError, "denied"):
                    tls.renew("admin@example.com", no_bind=True)
                upload.assert_not_called()
                self.assertFalse((self.root / ".origin-tls-work").exists())
        finally:
            os.chdir(previous)

    def test_current_certificate_still_checks_dns_token_expiry(self):
        previous = Path.cwd()
        os.chdir(self.root)
        try:
            with patch.object(tls, "secret", side_effect=RuntimeError(
                    "DNS token expires within 14 days; run origin_tls_bootstrap.py",
            )) as secret, \
                    patch.object(tls, "state_restore", return_value=self.root), \
                    patch.object(tls, "certificate_current", return_value=True), \
                    patch.object(tls, "upload") as upload:
                with self.assertRaisesRegex(RuntimeError, "origin_tls_bootstrap"):
                    tls.renew("admin@example.com", no_bind=True)
                secret.assert_called_once_with(tls.TOKEN_SECRET)
                upload.assert_not_called()
                self.assertFalse((self.root / ".origin-tls-work").exists())
        finally:
            os.chdir(previous)

    def test_current_certificate_checks_token_without_reissuing(self):
        previous = Path.cwd()
        os.chdir(self.root)
        try:
            with patch.object(tls, "secret", side_effect=["dns-token", "saved-state"]) as secret, \
                    patch.object(tls, "state_restore", return_value=self.root), \
                    patch.object(tls, "certificate_current", return_value=True), \
                    patch.object(tls.subprocess, "run") as certbot, \
                    patch.object(tls, "upload") as upload, \
                    patch.object(tls, "AZURE_UPLOAD", True):
                tls.renew("admin@example.com", no_bind=True)
                self.assertEqual(secret.call_args_list[0].args, (tls.TOKEN_SECRET,))
                certbot.assert_not_called()
                upload.assert_called_once_with(self.root)
        finally:
            os.chdir(previous)

    def test_no_azure_upload_without_custom_domains(self):
        previous = Path.cwd()
        os.chdir(self.root)
        try:
            with patch.object(tls, "secret", side_effect=["dns-token", "saved-state"]), \
                    patch.object(tls, "state_restore", return_value=self.root), \
                    patch.object(tls, "certificate_current", return_value=True), \
                    patch.object(tls.subprocess, "run") as certbot, \
                    patch.object(tls, "upload") as upload, patch.object(tls, "bind") as bind:
                tls.renew("admin@example.com")
                certbot.assert_not_called()
                upload.assert_not_called()
                bind.assert_not_called()
        finally:
            os.chdir(previous)

    def test_boinc_lan_hook_accepts_only_its_own_host(self):
        with patch.dict(os.environ, CERTBOT_DOMAIN="usnewsmap.com",
                        CERTBOT_VALIDATION="challenge"), patch.object(tls, "cloudflare") as cf:
            with self.assertRaises(ValueError):
                tls.challenge(target="boinc-lan")
            cf.assert_not_called()

    def test_boinc_lan_publishes_deploy_pem_and_never_touches_azure_origin(self):
        previous = Path.cwd()
        os.chdir(self.root)
        pem = self.root / "pem"
        pem.mkdir()
        (pem / "privkey.pem").write_text("KEY\n")
        (pem / "fullchain.pem").write_text("CHAIN\n")
        spec = tls.TARGETS["boinc-lan"]
        try:
            with patch.object(tls, "secret", side_effect=[
                    "dns-token", "saved-state", "old-deploy", {},
            ]) as secret, \
                    patch.object(tls, "state_restore", return_value=pem), \
                    patch.object(tls, "certificate_current", return_value=True) as current, \
                    patch.object(tls, "upload") as upload, patch.object(tls, "bind") as bind:
                tls.renew("admin@example.com", target="boinc-lan")
            self.assertEqual(secret.call_args_list[1].args, (spec["state"],))
            self.assertEqual(current.call_args.args[1], ("boinc.usnewsmap.com",))
            self.assertEqual(secret.call_args.args, (spec["deploy"], "KEY\nCHAIN\n"))
            upload.assert_not_called()
            bind.assert_not_called()
        finally:
            os.chdir(previous)

    def test_boinc_lan_unchanged_certificate_writes_no_new_secret_version(self):
        pem = self.root
        (pem / "privkey.pem").write_text("KEY\n")
        (pem / "fullchain.pem").write_text("CHAIN\n")
        with patch.object(tls, "secret", return_value="KEY\nCHAIN\n") as secret:
            self.assertFalse(tls.deploy_pem(pem, "deploy"))
        secret.assert_called_once_with("deploy", missing_ok=True)

    def test_boinc_lan_bootstrap_gives_host_read_on_deploy_secret_only(self):
        spec = tls.TARGETS["boinc-lan"]
        with patch.object(tls, "secret", return_value="exists"), \
                patch.object(bootstrap, "az") as azure:
            bootstrap.main(["--boinc-lan"])
        grants = [(c.args[c.args.index("--assignee-object-id") + 1],
                   c.args[c.args.index("--role") + 1],
                   c.args[c.args.index("--scope") + 1]) for c in azure.call_args_list]
        host = [g for g in grants if g[0] == bootstrap.BOINC_HOST_PRINCIPAL]
        self.assertEqual(host, [(bootstrap.BOINC_HOST_PRINCIPAL, "Key Vault Secrets User",
                                 bootstrap.vault_scope() + "/secrets/" + spec["deploy"])])

    def test_bootstrap_revokes_new_token_if_vault_write_fails(self):
        created = {"success": True, "result": {"id": "new-id", "value": "new-secret"}}
        with patch.object(tls, "azure_token", return_value="azure-token"), \
                patch.object(tls, "request", side_effect=[
                    RuntimeError("GET vault: HTTP 404"), created, {"success": True},
                ]) as request, \
                patch.object(tls, "secret", side_effect=[
                    "operator-token", RuntimeError("PUT vault: HTTP 403"), "operator-token",
                ]):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                bootstrap.bootstrap_credentials()
            deletion = request.call_args
            self.assertEqual(deletion.args[0], "DELETE")
            self.assertTrue(deletion.args[1].endswith("/tokens/new-id"))

    def test_explicit_rotation_replaces_current_token_without_other_vault_or_role_writes(self):
        existing = {
            "value": "old-secret", "attributes": {"exp": 9999999999},
            "tags": {"cloudflare-token-id": "old-id"},
        }
        created = {"success": True, "result": {"id": "new-id", "value": "new-secret"}}
        with patch.object(bootstrap, "read_existing_token", return_value=existing), \
                patch.object(bootstrap, "operator_token", return_value="operator-token"), \
                patch.object(tls, "request", side_effect=[created, {"success": True}]) as request, \
                patch.object(tls, "secret", return_value={}) as secret, \
                patch.object(bootstrap, "provision_vault") as provision, \
                patch.object(bootstrap, "az") as azure:
            bootstrap.main(["--rotate-dns-token"])
        provision.assert_not_called()
        azure.assert_not_called()
        secret.assert_called_once()
        self.assertEqual(secret.call_args.args, (tls.TOKEN_SECRET, "new-secret"))
        self.assertEqual(secret.call_args.kwargs["tags"], {"cloudflare-token-id": "new-id"})
        self.assertEqual(request.call_args_list[0].args[0], "POST")
        self.assertEqual(request.call_args.args[0], "DELETE")
        self.assertTrue(request.call_args.args[1].endswith("/tokens/old-id"))
        policy = request.call_args_list[0].args[3]["policies"]
        self.assertEqual(policy, [{
            "effect": "allow",
            "resources": {f"com.cloudflare.api.account.zone.{tls.ZONE}": "*"},
            "permission_groups": [{"id": "4755a26eedb94da69e1066d98aa820be"}],
        }])

    def test_normal_credential_check_does_not_replace_current_token(self):
        with patch.object(bootstrap, "read_existing_token", return_value={
            "attributes": {"exp": 9999999999},
        }), patch.object(tls, "request") as request, patch.object(tls, "secret") as secret:
            bootstrap.rotate_dns_token()
        request.assert_not_called()
        secret.assert_not_called()

    def test_explicit_rotation_requires_tracked_predecessor_before_creating_token(self):
        with patch.object(bootstrap, "read_existing_token", return_value={
            "attributes": {"exp": 9999999999},
        }), patch.object(tls, "request") as request:
            with self.assertRaisesRegex(RuntimeError, "existing tracked DNS token"):
                bootstrap.rotate_dns_token(force=True)
        request.assert_not_called()

    def test_vault_bootstrap_limits_policy_exception_and_operator_permissions(self):
        created_templates = []

        def az(*args):
            if args[:4] == ("ad", "signed-in-user", "show", "--query"):
                return json.dumps("operator-object-id").encode()
            if args[:3] == ("deployment", "group", "create"):
                path = Path(args[args.index("--template-file") + 1])
                created_templates.append(json.loads(path.read_text()))
            if args[:3] == ("role", "assignment", "list"):
                return b"[]"
            return b"{}"

        with patch.object(bootstrap, "az", side_effect=az) as azure, \
                patch.object(tls, "azure_token", return_value="management-token"), \
                patch.object(tls, "request", side_effect=[
                    RuntimeError("GET management: HTTP 404"), {}, {}, {},
                ]) as request:
            bootstrap.provision_vault()
        vault = created_templates[0]["resources"][0]
        self.assertEqual(vault["properties"]["publicNetworkAccess"], "Disabled")
        self.assertTrue(vault["properties"]["enableRbacAuthorization"])
        diagnostic, exemption, enable_network = request.call_args_list[1:]
        self.assertIn(bootstrap.vault_scope() + "/providers/Microsoft.Insights/diagnosticSettings/",
                      diagnostic.args[1])
        self.assertEqual(diagnostic.args[3]["properties"], {
            "workspaceId": bootstrap.WORKSPACE,
            "logs": [{"category": "AuditEvent", "enabled": True}],
        })
        self.assertIn(bootstrap.vault_scope() + "/providers/Microsoft.Authorization/policyExemptions/",
                      exemption.args[1])
        self.assertEqual(exemption.args[3]["properties"]["exemptionCategory"], "Mitigated")
        self.assertEqual(enable_network.args[0], "PATCH")
        self.assertIn(bootstrap.vault_scope() + "?", enable_network.args[1])
        role_call = azure.call_args_list[-1].args
        self.assertEqual(role_call[role_call.index("--assignee-object-id") + 1],
                         "operator-object-id")
        self.assertEqual(role_call[role_call.index("--scope") + 1], bootstrap.vault_scope())
        self.assertFalse(list(Path.cwd().glob(".origin-tls-vault-*.json")))

    def test_bootstrap_cli_pins_subscription_for_resource_writes(self):
        commands = (
            ("deployment", "group", "create", "--resource-group", "rg-usnm-prod"),
            ("role", "assignment", "create", "--scope", bootstrap.vault_scope()),
            ("role", "definition", "create", "--role-definition", "public-role.json"),
        )
        with patch.object(bootstrap.subprocess, "check_output", return_value=b"{}") as run:
            for args in commands:
                bootstrap.az(*args)
                argv = run.call_args.args[0]
                self.assertEqual(argv[argv.index("--subscription") + 1], tls.SUBSCRIPTION)

    def test_existing_vault_receives_audit_diagnostics_without_recreation(self):
        officer = {"roleDefinitionId": "/providers/Microsoft.Authorization/roleDefinitions/"
                   "b86a8fe4-44ce-4948-aee5-eccb2c155cd7"}
        with patch.object(bootstrap, "az", side_effect=[
                b'"operator"', json.dumps([officer]).encode(),
        ]) as azure, \
                patch.object(tls, "azure_token", return_value="management-token"), \
                patch.object(tls, "request", return_value={"tags": bootstrap.VAULT_MARK}) as request:
            bootstrap.provision_vault()
        self.assertFalse(any(call.args[:3] == ("deployment", "group", "create")
                             for call in azure.call_args_list))
        diagnostic = request.call_args_list[1]
        self.assertEqual(diagnostic.args[0], "PUT")
        self.assertIn("/diagnosticSettings/usnm-origin-tls?", diagnostic.args[1])
        self.assertEqual(diagnostic.args[3]["properties"]["workspaceId"], bootstrap.WORKSPACE)

    def test_bootstrap_waits_for_rbac_then_accepts_missing_secret(self):
        with patch.object(tls, "azure_token", return_value="vault-token"), \
                patch.object(tls, "request", side_effect=[
                    RuntimeError("GET vault: HTTP 403"), RuntimeError("GET vault: HTTP 404"),
                ]) as request, \
                patch.object(bootstrap.time, "monotonic", side_effect=[0, 0, 0]), \
                patch.object(bootstrap.time, "sleep") as sleep:
            self.assertEqual(bootstrap.read_existing_token(), {})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(10)

    def test_bootstrap_rbac_wait_is_bounded_and_preserves_error(self):
        denied = RuntimeError("GET vault: HTTP 403")
        with patch.object(tls, "azure_token", return_value="vault-token"), \
                patch.object(tls, "request", side_effect=denied) as request, \
                patch.object(bootstrap.time, "monotonic", side_effect=[0, 0, 0, 300]), \
                patch.object(bootstrap.time, "sleep") as sleep:
            with self.assertRaises(RuntimeError) as raised:
                bootstrap.read_existing_token()
        self.assertIs(raised.exception, denied)
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(10)

    def test_bootstrap_does_not_retry_other_vault_errors(self):
        failure = RuntimeError("GET vault: HTTP 500")
        with patch.object(tls, "azure_token", return_value="vault-token"), \
                patch.object(tls, "request", side_effect=failure) as request, \
                patch.object(bootstrap.time, "sleep") as sleep:
            with self.assertRaises(RuntimeError) as raised:
                bootstrap.read_existing_token()
        self.assertIs(raised.exception, failure)
        request.assert_called_once()
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
