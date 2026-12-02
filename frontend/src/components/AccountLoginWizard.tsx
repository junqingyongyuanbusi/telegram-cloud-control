import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Form, Input, Modal, Select, Steps, Typography } from 'antd';
import { useTranslation } from 'react-i18next';
import { accountLoginApi, taskApi } from '../api/endpoints';
import { ApiError } from '../api/client';
import type { AccountOut, GroupOut, LoginStep, LoginStepResponse, ProxyOut } from '../api/types';

interface Props {
  open: boolean;
  /** 「重新登录」已有号时传；新建登录时为空 */
  account?: AccountOut | null;
  groups: GroupOut[];
  proxies: ProxyOut[];
  onCancel: () => void;
  /** 走到 done 之后通知列表刷新 */
  onDone: () => void;
}

interface StartForm {
  /** 已有账号重新登录时可以留空：后端用 phone_enc 里加密保存的号码 */
  phone?: string;
  group_id?: string;
  proxy_id?: string;
}

interface LoginTaskResult {
  step?: LoginStep;
  delivery?: string | null;
  next_type?: string | null;
}

const STEP_INDEX: Record<LoginStep, number> = {
  code_required: 1,
  password_required: 2,
  done: 3,
};

function parseLoginTaskResult(raw: unknown): LoginTaskResult {
  if (!raw || typeof raw !== 'object') return {};
  const obj = raw as Record<string, unknown>;
  const step = obj.step;
  return {
    step: step === 'code_required' || step === 'password_required' || step === 'done' ? step : undefined,
    delivery: typeof obj.delivery === 'string' ? obj.delivery : null,
    next_type: typeof obj.next_type === 'string' ? obj.next_type : null,
  };
}

/**
 * 单号登录向导：手机号 → 验证码 → 两步密码。
 * 每一步 API 只负责入队任务，页面轮询关联任务结果后才按 Worker 的真实结论推进步骤。
 */
export function AccountLoginWizard({ open, account, groups, proxies, onCancel, onDone }: Props) {
  const { t } = useTranslation(['accounts', 'common']);
  const [form] = Form.useForm();
  const [step, setStep] = useState(0);
  const [accountId, setAccountId] = useState<string | null>(account?.id ?? null);
  const [message, setMessage] = useState('');
  const [taskId, setTaskId] = useState<string | null>(null);
  const [pendingTaskId, setPendingTaskId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [delivery, setDelivery] = useState<string | null>(null);
  const [nextType, setNextType] = useState<string | null>(null);
  const touchedRef = useRef(false);

  const waiting = pendingTaskId !== null;
  const busy = submitting || waiting;

  useEffect(() => {
    if (!open) return;
    touchedRef.current = false;
    form.resetFields();
    setStep(0);
    setAccountId(account?.id ?? null);
    setMessage('');
    setTaskId(null);
    setPendingTaskId(null);
    setError(null);
    setDelivery(null);
    setNextType(null);

    if (!account?.id) return;
    let cancelled = false;
    accountLoginApi
      .state(account.id, true)
      .then((state) => {
        if (cancelled || touchedRef.current) return;
        setDelivery(state.delivery || null);
        setNextType(state.next_type || null);
        if (state.step === 'password_required') {
          setStep(STEP_INDEX.password_required);
          setMessage(t('accounts:loginWizard.passwordRequiredMessage'));
        } else if (state.step === 'code_required') {
          setStep(STEP_INDEX.code_required);
          setMessage(t('accounts:loginWizard.codeSentMessage'));
        }
      })
      .catch(() => {
        // 404 表示当前没有进行中的登录会话，正常从第 0 步开始
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, account?.id]);

  // 轮询当前提交的登录任务，拿到 Worker 的真实结果后再推进到下一步或报具体错误
  useEffect(() => {
    if (!open || !pendingTaskId) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let tries = 0;

    const poll = async () => {
      tries += 1;
      try {
        const task = await taskApi.get(pendingTaskId, { silent: true });
        if (stopped) return;

        if (task.status === 'completed') {
          const result = parseLoginTaskResult(task.result);
          setPendingTaskId(null);
          setError(null);
          if (result.delivery) {
            setDelivery(result.delivery);
            setNextType(result.next_type || null);
          }
          if (result.step === 'done') {
            setStep(STEP_INDEX.done);
            setMessage(t('accounts:loginWizard.doneMessage'));
            onDone();
            return;
          }
          if (result.step === 'password_required') {
            setStep(STEP_INDEX.password_required);
            form.resetFields(['password']);
            setMessage(t('accounts:loginWizard.passwordRequiredMessage'));
            return;
          }
          if (result.step === 'code_required') {
            setStep(STEP_INDEX.code_required);
            form.resetFields(['code']);
            setMessage(t('accounts:loginWizard.codeSentMessage'));
            return;
          }
          return;
        }

        if (task.status === 'failed' || task.status === 'cancelled') {
          setPendingTaskId(null);
          setMessage('');
          setError(task.error || t('accounts:loginWizard.taskFailed'));
          return;
        }

        if (task.error) {
          setMessage(task.error);
        }
      } catch {
        // 短暂网络波动，继续重试直到超时
      }

      if (!stopped) {
        if (tries >= 60) {
          setPendingTaskId(null);
          setError(t('accounts:loginWizard.pollTimeout'));
          return;
        }
        timer = setTimeout(poll, tries < 10 ? 800 : 1500);
      }
    };

    timer = setTimeout(poll, 400);
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, pendingTaskId]);

  const applyQueuedStep = (res: LoginStepResponse) => {
    setAccountId(res.account_id);
    setMessage(res.message || '');
    setTaskId(res.task_id ?? null);
    if (res.task_id) {
      setPendingTaskId(res.task_id);
      return;
    }
    setStep(STEP_INDEX[res.step] ?? 0);
    if (res.step === 'done') {
      onDone();
    }
  };

  const fail = (err: unknown) => {
    setError(err instanceof ApiError ? err.message : t('accounts:loginWizard.operationFailed'));
  };

  const handleStart = async (values: StartForm) => {
    touchedRef.current = true;
    setSubmitting(true);
    setError(null);
    setDelivery(null);
    setNextType(null);
    try {
      applyQueuedStep(
        await accountLoginApi.start({
          phone: values.phone?.trim() || undefined,
          group_id: values.group_id || null,
          proxy_id: values.proxy_id || null,
          account_id: account?.id ?? null,
        }),
      );
    } catch (err) {
      fail(err);
    } finally {
      setSubmitting(false);
    }
  };

  // 同一 auth key 的 ResendCode 会被 Telegram 判为「方式已用尽」；
  // 重新发起登录会换新的 auth key 和新码，这是唯一可靠的重发方式。
  const handleResend = async () => {
    if (!accountId || busy) return;
    touchedRef.current = true;
    setSubmitting(true);
    setError(null);
    setDelivery(null);
    setNextType(null);
    try {
      applyQueuedStep(await accountLoginApi.start({ account_id: accountId }));
    } catch (err) {
      fail(err);
    } finally {
      setSubmitting(false);
    }
  };

  const handleCode = async (values: { code: string }) => {
    if (!accountId) return;
    touchedRef.current = true;
    setSubmitting(true);
    setError(null);
    try {
      applyQueuedStep(await accountLoginApi.code(accountId, values.code.trim()));
    } catch (err) {
      fail(err);
    } finally {
      setSubmitting(false);
    }
  };

  const handlePassword = async (values: { password: string }) => {
    if (!accountId) return;
    touchedRef.current = true;
    setSubmitting(true);
    setError(null);
    try {
      applyQueuedStep(await accountLoginApi.password(accountId, values.password));
    } catch (err) {
      fail(err);
    } finally {
      setSubmitting(false);
    }
  };

  const handleFinish = async (values: Record<string, string>) => {
    if (busy) return undefined;
    if (step === 0) return handleStart(values as unknown as StartForm);
    if (step === 1) return handleCode(values as { code: string });
    if (step === 2) return handlePassword(values as { password: string });
    return undefined;
  };

  const appDelivery = !!delivery && delivery.includes('App');

  return (
    <Modal
      open={open}
      title={
        account
          ? t('accounts:loginWizard.titleRelogin', { phone: account.phone_masked })
          : t('accounts:loginWizard.titleNew')
      }
      onCancel={onCancel}
      onOk={() => {
        if (step === 3) {
          onCancel();
          return;
        }
        if (busy) return;
        form.submit();
      }}
      okText={
        step === 3
          ? t('accounts:loginWizard.okDone')
          : step === 1
            ? t('accounts:loginWizard.okSubmitCode')
            : step === 2
              ? t('accounts:loginWizard.okSubmitPassword')
              : t('accounts:loginWizard.okSendCode')
      }
      cancelText={step === 3 ? t('common:close') : t('common:cancel')}
      confirmLoading={busy}
      maskClosable={false}
      width={520}
    >
      <Steps
        size="small"
        current={Math.min(step, 2)}
        status={step === 3 ? 'finish' : 'process'}
        items={[
          { title: t('accounts:loginWizard.steps.phone') },
          { title: t('accounts:loginWizard.steps.code') },
          { title: t('accounts:loginWizard.steps.password') },
        ]}
        style={{ marginBottom: 20 }}
      />

      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}

      {message ? (
        <Alert
          type={step === 3 ? 'success' : 'info'}
          showIcon
          style={{ marginBottom: 12 }}
          message={message}
          description={
            taskId ? (
              <Typography.Text type="secondary">
                {t('accounts:loginWizard.relatedTask', { taskId })}
              </Typography.Text>
            ) : null
          }
        />
      ) : null}

      {step === 1 && delivery ? (
        <Alert
          type={appDelivery ? 'warning' : 'info'}
          showIcon
          style={{ marginBottom: 12 }}
          message={
            appDelivery
              ? t('accounts:loginWizard.deliveryAppTitle')
              : t('accounts:loginWizard.deliveryOtherTitle', { delivery })
          }
          description={
            appDelivery
              ? nextType
                ? t('accounts:loginWizard.deliveryAppWithNext', { nextType })
                : t('accounts:loginWizard.deliveryAppNoNext')
              : t('accounts:loginWizard.deliveryOtherDesc')
          }
        />
      ) : null}

      <Form form={form} layout="vertical" onFinish={handleFinish} autoComplete="off">
        {step === 0 ? (
          <>
            <Form.Item
              label={t('accounts:loginWizard.phoneLabel')}
              name="phone"
              initialValue=""
              rules={[{ required: !account, message: t('accounts:loginWizard.phoneRequired') }]}
              extra={
                account
                  ? t('accounts:loginWizard.phoneExtraExisting')
                  : t('accounts:loginWizard.phoneExtraNew')
              }
            >
              <Input
                placeholder={account ? t('accounts:loginWizard.phonePlaceholderExisting') : '+12025550143'}
                allowClear
              />
            </Form.Item>
            <Form.Item label={t('accounts:loginWizard.groupLabel')} name="group_id">
              <Select
                allowClear
                placeholder={t('accounts:loginWizard.groupPlaceholder')}
                options={groups.map((g) => ({ value: g.id, label: g.name }))}
              />
            </Form.Item>
            <Form.Item label={t('accounts:loginWizard.proxyLabel')} name="proxy_id">
              <Select
                allowClear
                placeholder={t('accounts:loginWizard.proxyPlaceholder')}
                options={proxies.map((p) => ({ value: p.id, label: `${p.name} (${p.endpoint})` }))}
              />
            </Form.Item>
          </>
        ) : null}

        {step === 1 ? (
          <Form.Item
            label={t('accounts:loginWizard.codeLabel')}
            name="code"
            rules={[{ required: true, message: t('accounts:loginWizard.codeRequired') }]}
            extra={t('accounts:loginWizard.codeExtra')}
          >
            <Input placeholder="12345" allowClear autoFocus />
          </Form.Item>
        ) : null}

        {step === 2 ? (
          <Form.Item
            label={t('accounts:loginWizard.passwordLabel')}
            name="password"
            rules={[{ required: true, message: t('accounts:loginWizard.passwordRequired') }]}
            extra={t('accounts:loginWizard.passwordExtra')}
          >
            <Input.Password placeholder={t('accounts:loginWizard.passwordPlaceholder')} autoFocus />
          </Form.Item>
        ) : null}

        {step === 1 || step === 2 ? (
          <Button type="link" size="small" onClick={handleResend} disabled={busy} style={{ padding: 0 }}>
            {t('accounts:loginWizard.resendCode')}
          </Button>
        ) : null}

        {step === 3 ? (
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
            {t('accounts:loginWizard.doneTip')}
          </Typography.Paragraph>
        ) : null}
      </Form>
    </Modal>
  );
}

export default AccountLoginWizard;
