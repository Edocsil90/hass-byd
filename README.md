# BYD Custom para Home Assistant

[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Security audit](https://github.com/Edocsil90/hass-byd/actions/workflows/security-audit.yml/badge.svg)](https://github.com/Edocsil90/hass-byd/actions/workflows/security-audit.yml)
[![Validate](https://github.com/Edocsil90/hass-byd/actions/workflows/validate.yml/badge.svg)](https://github.com/Edocsil90/hass-byd/actions/workflows/validate.yml)

Integração de veículos BYD com o cliente da API incluído: não instala o `pyBYD` nem qualquer outro pacote. Lê a telemetria, recebe atualizações em tempo real por MQTT e controla fechaduras, climatização, janelas e aquecimentos.

> [!WARNING]
> Projeto não oficial, sem ligação à BYD. Usa a API privada da app, que pode mudar sem aviso. Os comandos remotos atuam sobre um carro real: use por sua conta e risco.

## Antes de instalar

1. **Crie uma conta BYD só para o Home Assistant.** A BYD permite uma sessão por conta; se usar a sua, a app termina a sessão.
2. **Partilhe o carro com essa conta** na app (*Família e amigos*), com permissão de controlo e, se quiser o mapa, de localização. Aceite o convite na conta nova.
3. **Defina o PIN de controlo (6 dígitos) com sessão iniciada na conta nova.** O PIN é por conta: o da conta principal não serve.
4. **Atenção à palavra-passe:** a app da BYD só usa os primeiros 21 caracteres. A integração faz o mesmo corte, por isso pode escrevê-la inteira.

Requer o Home Assistant 2026.2 ou mais recente.

> [!IMPORTANT]
> Use o Home Assistant **2026.12.2 ou mais recente**. As versões anteriores têm [falhas de segurança críticas](https://www.home-assistant.io/blog/2026/12/11/critical-security-update-in-home-assistant-2026-12-2/) na biblioteca `orjson`. A falha é do Home Assistant, não desta integração, mas afeta toda a instalação.

## Instalação

**HACS (recomendado)**

[![Abrir no HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Edocsil90&repository=hass-byd&category=Integration)

Ou à mão: no HACS, menu ⋮ → *Repositórios personalizados* → `https://github.com/Edocsil90/hass-byd`, tipo *Integração* → transferir **BYD Custom** → reiniciar o Home Assistant.

**Manual:** copie `custom_components/byd_custom` para a pasta `custom_components` da configuração e reinicie.

Depois: *Definições → Dispositivos e serviços → Adicionar integração → BYD Custom*. Portugal usa o servidor europeu, escolhido a partir do país da conta.

## Opções

| Opção | Predefinição | Notas |
|---|---|---|
| Pedir o PIN para destrancar e abrir janelas | Ligado | Ver [PIN](#pin) |
| Intervalo da telemetria | 300 s | Cada leitura acorda o carro. Se a BYD responder «ocupado», o intervalo aumenta sozinho até 8 vezes. |
| Seguir a localização | Ligado | Desligado, a posição nunca é pedida |
| Intervalo da localização | 600 s | |
| Duração da climatização | 15 min | O carro desliga-a no fim |
| Atualizações em tempo real (MQTT) | Ligado | Sem MQTT, tudo funciona por leitura periódica |

Para mudar o PIN, a palavra-passe ou o país: *Reconfigurar*, no menu da integração.

## Entidades

| Tipo | Entidades |
|---|---|
| Fechadura | Portas |
| Climatização | Ligar/desligar, temperatura, ventilador (1 a 7), calor e frio máximos |
| Interruptores | Climatização a 21 °C, janelas, aquecimento da bateria e do volante, suspender leituras |
| Localização | Posição do carro |
| Sensores | Bateria, autonomia, odómetro, velocidade, temperaturas, pressão dos pneus, potência, carregamento, consumos, combustível (híbridos) |
| Sensores binários | Ligado à rede, a carregar, carregador ligado, portas, janelas, fechaduras, ar condicionado |

Só são criados os comandos que o carro declara suportar. As janelas abrem apenas uma fresta, para ventilar: a BYD não permite mais do que isso à distância.

Com o carro em repouso, a BYD não informa o estado das fechaduras. A integração mostra «desconhecido» em vez de repetir um valor antigo.

## PIN

Para destrancar e para abrir janelas, o PIN é verificado duas vezes: aqui, contra o que está guardado, e junto da BYD, imediatamente antes do comando.

**No ecrã,** a fechadura pede o PIN ao destrancar. Trancar nunca o pede.

**Numa automatização,** indique-o:

```yaml
action: lock.unlock
target:
  entity_id: lock.byd_seal_lock
data:
  code: !secret byd_pin
```

**As janelas** usam uma ação própria, porque um interruptor não consegue pedir um PIN (o interruptor continua a fechá-las). Com este *script*, o Home Assistant pede-o ao executar:

```yaml
script:
  abrir_janelas_do_carro:
    alias: Abrir janelas do carro
    trace:
      stored_traces: 0
    fields:
      pin:
        name: PIN
        required: true
        selector:
          text:
            type: password
    sequence:
      - action: byd_custom.open_windows
        data:
          pin: "{{ pin }}"
```

Se preferir não o introduzir de cada vez, desligue a opção. O PIN guardado continua a ser confirmado junto da BYD.

## Migrar do `hass-byd-vehicle`

As duas integrações podem estar instaladas ao mesmo tempo: o domínio, os `unique_id` (`byd_custom_…`) e os dispositivos são diferentes. A ação `byd_custom.adopt_legacy_entity_ids` transfere depois os `entity_id` antigos para as entidades novas, incluindo os que tiver renomeado, e os dashboards e automatizações continuam a funcionar.

1. Faça uma cópia de segurança.
2. **Desative** a integração antiga (menu ⋮ → *Desativar*). Não a remova ainda. Assim não disputam a sessão da mesma conta.
3. Instale e configure a BYD Custom.
4. Em *Ferramentas de programação → Ações*, execute `byd_custom.adopt_legacy_entity_ids`. Por omissão só simula e mostra o que vai mudar.
5. Execute de novo com `dry_run: false`. As entidades antigas passam a `…_legacy`; nada é apagado.
6. Confirme que está tudo bem e remova a integração antiga. O histórico anterior fica com as entidades `…_legacy`.

A rever à mão:

- **Automatizações que usam `device_id`**: o dispositivo é novo. As que usam `entity_id` não precisam de alterações.
- **`charge_state`** passa de número a texto: `not_charging`, `charging`, `waiting`, `idle`.
- **`charge_remaining_time`** passa de `HH:MM` a minutos.

Funções da integração antiga que esta **não** tem: botões (buzina, luzes, bagageira, desligar o carro), aquecimento e ventilação dos bancos, agendamento de carga e de climatização, início de carga, atualizações OTA, caixa de mensagens, histórico de manutenção, análise de energia e avisos de avaria.

## Problemas

| Sintoma | Causa provável |
|---|---|
| Início de sessão recusado | País errado, ou a palavra-passe da conta principal em vez da da conta dedicada |
| «A conta não tem veículos» | O convite de partilha ainda não foi aceite na conta nova |
| Comandos desligados e aviso em *Reparações* | A BYD recusou o PIN. Confirme-o na app e use *Reconfigurar* |
| A sessão da app termina sozinha | A app e o Home Assistant usam a mesma conta |
| Dados parados | O carro está em repouso ou sem rede; os últimos valores mantêm-se |

Para um registo detalhado, já sem dados pessoais:

```yaml
logger:
  logs:
    custom_components.byd_custom: debug
```

Os diagnósticos descarregam-se no menu ⋮ da integração e também vêm mascarados.

## Desenvolvimento

```bash
pip install -r requirements_lint.txt -r requirements_test.txt
ruff check . && ruff format --check . && bandit -r custom_components && pytest
```

Os testes usam uma nuvem BYD simulada que fala o protocolo cifrado; não precisam de conta nem de carro.

```text
custom_components/byd_custom/
├── api/               cliente independente do Home Assistant
│   ├── client.py      sessão, pedidos assinados, leituras e comandos
│   ├── mqtt.py        cliente MQTT 5 em asyncio
│   ├── crypto.py      cifra e assinatura do protocolo
│   ├── models.py      dataclasses e validação dos dados
│   └── redaction.py   máscara de dados sensíveis
├── coordinator.py     estado do veículo, comandos e verificação do PIN
├── services.py        ações
└── …                  plataformas, configuração e diagnósticos
```

## Segurança, licença e créditos

Consulte o [SECURITY.md](SECURITY.md). Código sob licença [MIT](LICENSE).

O conhecimento do protocolo vem do [pyBYD](https://github.com/jkaberg/pyBYD) e do [hass-byd-vehicle](https://github.com/jkaberg/hass-byd-vehicle), de Joel Kåberg, também MIT. O [NOTICE](NOTICE) indica o que foi adaptado e a origem do ficheiro `bangcle_tables.bin`.
