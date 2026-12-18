{{/* Labels of every scenario */}}
{{- define "gvpn-e2e-scenarios.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}
