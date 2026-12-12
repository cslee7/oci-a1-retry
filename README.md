# oci-a1-retry

GitHub Actions가 5분마다 오라클 클라우드(오사카)에 Always Free A1 서버 생성을 시도합니다.

- 순서: 2 OCPU / 12GB → 안 되면 1 OCPU / 6GB (둘 다 Always Free 한도 안)
- "용량 부족", "요청 많음"은 정상으로 보고 다음 회차에 다시 시도 (실패 메일 없음)
- 성공하면 이슈를 열어 메일로 알리고, 이 워크플로를 스스로 끕니다
- 저장소가 **공개**일 때만 실행됩니다 (공개 저장소는 표준 러너가 무료)

필요한 Secrets: `OCI_USER_OCID`, `OCI_TENANCY_OCID`, `OCI_FINGERPRINT`, `OCI_PRIVATE_KEY`, `OCI_SUBNET_OCID`, `SSH_PUBLIC_KEY`

서버가 만들어지면 OCI 콘솔에서 이 API 키를 삭제하고, 이 저장소도 지워도 됩니다.
