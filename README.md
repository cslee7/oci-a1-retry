# oci-a1-retry

GitHub Actions가 오라클 클라우드(오사카)에 Always Free A1 서버 생성을 자동으로 계속 시도합니다.

- 90초마다 요청 1번씩, 2 OCPU / 12GB와 1 OCPU / 6GB를 번갈아 시도 (둘 다 Always Free 한도 안, 그 이상은 거부)
- GitHub 예약 실행은 하루 몇 번밖에 안 돌 때가 많아서, 한 번 실행되면 그 안에서 최대 5시간 30분 동안 재시도합니다
- "용량 부족"은 계속 재시도, "요청 많음"은 5분(300초) 쉬고 같은 사양으로 재시도 (실패 메일 없음)
- A1 서버가 이미 있으면 새로 만들지 않습니다 (중복 생성 방지)
- 성공하면 이슈를 열어 메일로 알리고 이 워크플로를 스스로 끕니다
- Secrets·권한 오류면 이슈를 한 번 열고 스스로 꺼집니다 (5분마다 실패 메일이 오지 않게)
- 공개 저장소라 로그가 공개됩니다: 공인 IP·OCID는 로그와 이슈에 적지 않습니다
- 저장소가 **공개**일 때만 실행됩니다 (공개 저장소는 표준 러너가 무료)

필요한 Secrets: `OCI_USER_OCID`, `OCI_TENANCY_OCID`, `OCI_FINGERPRINT`, `OCI_PRIVATE_KEY`, `OCI_SUBNET_OCID`, `SSH_PUBLIC_KEY`

서버가 만들어지면 OCI 콘솔에서 이 API 키를 삭제하고, 이 저장소의 Secrets(또는 저장소 전체)를 지워 주세요.
