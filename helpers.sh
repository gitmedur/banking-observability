# source ~/banking-observability/helpers.sh   (then start the port-forward, see README)
say() { local u=$1 m=$2; shift 2; curl -sS --max-time 900 localhost:8080/chat -H 'Content-Type: application/json' -d "$(jq -n --arg u "$u" --arg m "$m" '{user:$u, mode:$m, questions:$ARGS.positional}' --args "$@")" | jq -r '.answers[]'; }
pages() { oc -n soc-sim logs deploy/soc-hook --timestamps --since=${1:-30m} | grep '"team_path"' | cut -c1-230; }
events() { { oc -n qwen-demo logs deploy/banking-agent --since=${1:-30m}; oc -n bank-demo logs deploy/banking-mcp --since=${1:-30m}; } | grep '"type": "security_event"' | jq -r '[(.ts|floor|todate), .event, .customer, .mode, .rail, .rule, (.tool//"-")] | @tsv'; }
export AGENT_NS=qwen-demo BANK_NS=bank-demo KUADRANT_NS=kuadrant-system LOKI_NS=openshift-logging LOKISTACK=logging-loki
