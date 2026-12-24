aws sts get-caller-identity # Check AWS credentials
aws secretsmanager delete-secret --secret-id {SECRET_ID} --force-delete-without-recovery --region {AWS_REGION} # WARNING: Delete immediately a secret in AWS Secrets Manager

brew list --installed-on-request

docker builder prune # Remove unused build cache

gcloud auth revoke # Log out of gcloud (revoke the active account's credentials)

git reset --soft HEAD^ # Undo last commit but keep changes staged

linode-cli show-users
linode-cli set-user {USERNAME}

.venv/bin/activate # Python uv virtual environment activation
deactivate # Python uv virtual environment deactivation
